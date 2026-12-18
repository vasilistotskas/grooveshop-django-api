"""``ContentPage`` signals: its search index, and the purge of the legal
pages when a fact their generated blocks state changes."""

from __future__ import annotations

from django import db
from django.conf import settings
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django_tenants.utils import get_public_schema_name

from core.cache.invalidation import mark_model_stale
from core.publication import went_live
from meili.batching import queue_documents
from meili.tasks import delete_document_task
from page_config.legal_disclosures import (
    CHAT_FEATURE,
    SETTING_KEYS,
    TENANT_FIELDS,
)
from page_config.models import ContentPage, ContentPageTranslation
from tenant.celery import dispatch_on_commit
from tenant.features import STORE_FEATURES
from tenant.switches import on_switch_change

_CHAT = STORE_FEATURES[CHAT_FEATURE]

# The legal pages state what the store has switched on
# (``page_config.legal_disclosures``). A ``Tenant`` field is saved on the
# shared row, outside the store's schema, so its change queues the purge in
# the store's schema; so does the chat assistant's plan flag. The store's
# own settings are saved in its schema and purge at once (below), as do
# its pay ways and carriers (``page_config.cache_surfaces``).
on_switch_change(
    setting_keys=(),
    plan_flags=(*TENANT_FIELDS, _CHAT.plan.feature_flag),
    task="page_config.tasks.purge_legal_disclosures",
)

_DISCLOSURE_SETTINGS = frozenset(
    (*SETTING_KEYS, *(gate.setting_key for gate in _CHAT.settings))
)


@receiver(
    post_save,
    sender="extra_settings.Setting",
    dispatch_uid="page_config.purge_legal_disclosures_on_setting",
)
def purge_legal_disclosures_on_setting(sender, instance, **kwargs):
    """A setting a legal page states (the seller, the data protection
    officer, myDATA, the chat assistant's switch) was saved: purge the
    content pages after the commit.

    Only a store's own row: ``Setting`` is both shared and per store, and
    a row in the public schema is the platform's (one ``migrate`` writes
    there when it seeds a new setting's default), which no storefront
    reads, while a purge from ``public`` reaches every store.
    """
    if kwargs.get("raw") or instance.name not in _DISCLOSURE_SETTINGS:
        return
    if db.connection.schema_name == get_public_schema_name():
        return
    mark_model_stale(ContentPage)


@receiver(
    post_save,
    sender=ContentPage,
    dispatch_uid="page_config.reindex_content_page_translations",
)
def reindex_content_page_translations(sender, instance, **kwargs):
    """Re-queue translations when the parent ContentPage is saved (publish,
    unpublish, future ``published_at`` or slug change)."""
    _reindex_translations(instance)


@receiver(
    pre_delete,
    sender=ContentPage,
    dispatch_uid="page_config.delete_content_page_translations",
)
def delete_content_page_translations(sender, instance, **kwargs):
    """Remove translation documents from Meilisearch when a ContentPage is
    deleted. Cascade ``post_delete`` on ``ContentPageTranslation`` runs after
    the parent row is gone, so ``meili_filter()`` cannot read
    ``master.is_live`` there."""
    if settings.MEILISEARCH.get("OFFLINE", False):
        return
    index_name = ContentPageTranslation.get_meili_index_name()
    pks = list(
        ContentPageTranslation.objects.filter(master=instance).values_list(
            "pk", flat=True
        )
    )
    for pk in pks:
        dispatch_on_commit(
            delete_document_task,
            kwargs={"index_name": index_name, "document_pk": str(pk)},
        )


@receiver(went_live, dispatch_uid="page_config.index_content_page_gone_live")
def index_content_page_gone_live(sender, instance, **kwargs):
    """A content page scheduled for the future whose publish time passed."""
    if sender is ContentPage and isinstance(instance, ContentPage):
        _reindex_translations(instance)


def _reindex_translations(page: ContentPage) -> None:
    if settings.MEILISEARCH.get("OFFLINE", False):
        return
    pks = list(
        ContentPageTranslation.objects.filter(master=page).values_list(
            "pk", flat=True
        )
    )
    if pks:
        queue_documents("page_config", "contentpagetranslation", pks)
