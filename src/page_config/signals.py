"""Meilisearch indexing signals for ``ContentPage`` changes."""

from __future__ import annotations

from django.conf import settings
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from core.publication import went_live
from meili.batching import queue_documents
from meili.tasks import delete_document_task
from page_config.models import ContentPage, ContentPageTranslation
from tenant.celery import dispatch_on_commit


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
