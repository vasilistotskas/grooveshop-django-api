import logging

from django.apps import AppConfig
from django.db import models, transaction
from django.utils.translation import gettext_lazy as _

from meili.exceptions import MeiliTaskFailed
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)


class MeiliConfig(AppConfig):
    """The Meilisearch layer: ``IndexMixin``, the client, the index tasks and
    the management commands.

    Models and entry points: ``docs/app-map.md``. Read the files under
    ``docs/search/``.
    """

    default_auto_field = "django.db.models.BigAutoField"
    name = "meili"
    verbose_name = _("Search index")

    def ready(self):
        from django.apps import apps
        from django.conf import settings
        from django.db.models.signals import (
            post_delete,
            post_save,
        )

        from ._client import client as _client
        from .batching import collect_if_active
        from .models import IndexMixin

        # No import guard: celery is a hard runtime dependency, so this
        # cannot fail. Guarding it left the app silently indexing
        # synchronously with no way to tell why.
        from .tasks import (
            delete_document_task,
            index_document_task,
        )

        def add_model(**kwargs):
            """Signal handler for indexing documents on save.

            A save that leaves the instance non-indexable (deactivated,
            soft-deleted, unpublished, …) removes any existing document so
            stale data does not linger in the index — previously such a save
            returned early and the document stayed searchable forever.
            """
            model: IndexMixin = kwargs["instance"]

            if settings.MEILISEARCH.get("OFFLINE", False):
                return

            # Async outside DEBUG, when the setting allows it.
            use_async = (
                not settings.DEBUG and settings.MEILISEARCH["ASYNC_INDEXING"]
            )
            if use_async:
                logger.debug("Indexing/removing document async")
                if collect_if_active(
                    model._meta.app_label, model._meta.model_name, [model.pk]
                ):
                    return
                # index_document_task indexes qualifying instances and
                # deletes ones that no longer match meili_filter().
                dispatch_on_commit(
                    index_document_task,
                    kwargs={
                        "app_label": model._meta.app_label,
                        "model_name": model._meta.model_name,
                        "pk": model.pk,
                    },
                )
                return

            # Synchronous indexing for DEBUG mode or when Celery unavailable
            def _do_sync_index():
                try:
                    logger.debug("Indexing Document Sync")
                    serialized = model.meili_serialize()
                    pk = _get_document_pk(model)
                    geo = (
                        model.meili_geo()
                        if model._meilisearch["supports_geo"]
                        else None
                    )

                    document = {
                        **serialized,
                        "id": pk,
                        "pk": model._meta.pk.value_to_string(model),
                    }
                    if geo:
                        document["_geo"] = geo

                    task = _client.get_index(
                        type(model).get_meili_index_name()
                    ).add_documents([document])

                    if settings.DEBUG:
                        finished = _client.wait_for_task(task.task_uid)
                        if finished.status == "failed":
                            logger.error(
                                f"Failed to index {model._meta.label} "
                                f"pk={model.pk}: {finished.error}"
                            )
                            raise MeiliTaskFailed(
                                finished.error, operation="index"
                            )
                except Exception as e:
                    logger.error(
                        f"Error indexing {model._meta.label} pk={model.pk}: {e}"
                    )
                    if settings.DEBUG:
                        raise

            def _do_sync_remove():
                try:
                    logger.debug("Removing filtered-out document sync")
                    _client.get_index(
                        model.get_meili_index_name()
                    ).delete_document(_get_document_pk(model))
                except Exception as e:
                    logger.error(
                        f"Error removing filtered-out {model._meta.label} "
                        f"pk={model.pk}: {e}"
                    )
                    if settings.DEBUG:
                        raise

            # Index if the instance qualifies, otherwise remove any existing
            # document so it stops being searchable.
            if model.meili_filter():
                transaction.on_commit(_do_sync_index)
            else:
                transaction.on_commit(_do_sync_remove)

        def delete_model(**kwargs):
            """Signal handler for removing documents on delete."""
            model: IndexMixin = kwargs["instance"]

            if not model.meili_filter():
                return

            if settings.MEILISEARCH.get("OFFLINE", False):
                return

            # Async outside DEBUG, when the setting allows it.
            use_async = (
                not settings.DEBUG and settings.MEILISEARCH["ASYNC_INDEXING"]
            )
            if use_async:
                logger.debug("Deleting Document Async")
                dispatch_on_commit(
                    delete_document_task,
                    kwargs={
                        "index_name": type(model).get_meili_index_name(),
                        "document_pk": _get_document_pk(model),
                    },
                )
                return

            # Synchronous deletion for DEBUG mode or when Celery unavailable
            def _do_sync_delete():
                try:
                    logger.debug("Deleting Document Sync")
                    pk = _get_document_pk(model)
                    task = _client.get_index(
                        type(model).get_meili_index_name()
                    ).delete_document(pk)

                    if settings.DEBUG:
                        finished = _client.wait_for_task(task.task_uid)
                        if finished.status == "failed":
                            logger.error(
                                f"Failed to delete {model._meta.label} "
                                f"pk={model.pk}: {finished.error}"
                            )
                            raise MeiliTaskFailed(
                                finished.error, operation="index"
                            )
                except Exception as e:
                    logger.error(
                        f"Error deleting {model._meta.label} pk={model.pk}: {e}"
                    )
                    if settings.DEBUG:
                        raise

            transaction.on_commit(_do_sync_delete)

        def _get_document_pk(model: IndexMixin) -> str:
            """Extract the document primary key based on model configuration."""
            if model._meilisearch["primary_key"] == "pk":
                return model._meta.pk.value_to_string(model)
            field = model._meta.get_field(model._meilisearch["primary_key"])
            assert isinstance(field, models.Field)
            return field.value_to_string(model)

        def _discover_indexable_models():
            """
            Discover all models that inherit from IndexMixin.

            Uses Django's app registry to find all concrete models,
            checking the full MRO (Method Resolution Order) for IndexMixin.
            This correctly handles multiple inheritance scenarios.
            """

            indexable_models = []

            for model in apps.get_models():
                # Skip abstract models
                if model._meta.abstract:
                    continue

                # Check if IndexMixin is anywhere in the MRO
                if IndexMixin in model.__mro__:
                    # Initialize _meilisearch if not already set
                    # This handles cases where __init_subclass__ wasn't called
                    # due to MRO ordering with other mixins
                    if not hasattr(model, "_meilisearch"):
                        _initialize_meilisearch_config(model)
                    indexable_models.append(model)

            return indexable_models

        def _initialize_meilisearch_config(model):
            """Initialize _meilisearch configuration for a model."""
            from .models import _Meili

            meta = model.MeiliMeta
            index_name = getattr(meta, "index_name", None) or model.__name__
            primary_key = getattr(meta, "primary_key", "pk")
            supports_geo = getattr(meta, "supports_geo", False)
            include_pk_in_search = getattr(meta, "include_pk_in_search", False)

            try:
                index_settings = model.get_meili_settings()
            except Exception as e:
                logger.error(
                    f"Failed to get meili settings for {model.__name__}: {e}"
                )
                return

            # Initialize _meilisearch configuration
            model._meilisearch = _Meili(
                primary_key=primary_key,
                base_index_name=index_name,
                displayed_fields=index_settings.displayed_fields,
                searchable_fields=index_settings.searchable_fields,
                filterable_fields=index_settings.filterable_fields,
                sortable_fields=index_settings.sortable_fields,
                supports_geo=supports_geo,
                include_pk_in_search=include_pk_in_search,
                tasks=[],
            )

            logger.debug(f"Initialized _meilisearch for {model.__name__}")

            # IMPORTANT: we do NOT create the Meilisearch index here.
            #
            # `ready()` runs during Django startup in the public schema, so
            # `get_meili_index_name()` would return the bare (un-prefixed)
            # base name — e.g. "ProductTranslation" — and create it, which
            # is wrong under multi-tenancy: every tenant needs its own
            # `{schema}__ProductTranslation` index, and the public schema
            # itself does not store tenant-scoped documents at all.
            #
            # Per-tenant indexes are provisioned at the correct tenant
            # boundaries instead:
            #   * `src/tenant/provisioning.py` (`_create_meili_indexes`)
            #     creates them when a store is provisioned.
            #   * `meili.management.commands.meilisearch_sync_all_indexes`
            #     and `meilisearch_sync_index.py` create + re-settings any
            #     missing indexes.
            #   * The signal handlers below call `add_documents`, which
            #     auto-creates the index on first write as a last-resort
            #     safety net.

        # Discover and connect signals for all indexable models
        indexable_models = _discover_indexable_models()

        for model in indexable_models:
            # weak=False is required: add_model/delete_model are closures
            # defined inside ready(), so with Django's default weak references
            # they would be garbage-collected once ready() returns, silently
            # disconnecting the receivers and stopping all signal-driven
            # indexing/deletion.
            post_save.connect(
                add_model,
                sender=model,
                dispatch_uid=f"meili_save_{model._meta.label}",
                weak=False,
            )
            post_delete.connect(
                delete_model,
                sender=model,
                dispatch_uid=f"meili_delete_{model._meta.label}",
                weak=False,
            )

        if settings.DEBUG:
            logger.info(
                f"Meilisearch: Connected signals for {len(indexable_models)} models: "
                f"{[m._meta.label for m in indexable_models]}"
            )
