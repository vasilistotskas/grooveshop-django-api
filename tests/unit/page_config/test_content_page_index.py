"""Unit tests for ``ContentPageTranslation`` Meilisearch indexing and signals."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.test import override_settings

from blog.factories.post import BlogPostFactory
from core.publication import went_live
from meili import _client as meili_client
from meili.tasks import index_document_task
from page_config.models import ContentPage, ContentPageTranslation

pytestmark = pytest.mark.django_db


@contextmanager
def queued_batches():
    """Indexing switched on, capturing batched ``index_documents_task`` calls."""
    online = {**settings.MEILISEARCH, "OFFLINE": False, "ASYNC_INDEXING": True}
    with (
        override_settings(MEILISEARCH=online),
        patch("meili.tasks.index_documents_task.apply_async") as dispatch,
    ):
        yield dispatch


def _make_page(*, slug: str = "shipping-policy", is_published: bool = True):
    page = ContentPage.objects.create(slug=slug, is_published=is_published)
    page.set_current_language("el")
    page.title = "Πολιτική Παράδοσης"
    page.body = "<p>Γρήγορη <strong>αποστολή</strong> παντού.</p>"
    page.save()
    return page


def test_content_page_document_carries_greeklish_and_a_plain_body():
    page = _make_page()
    translation = ContentPageTranslation.objects.get(
        master=page, language_code="el"
    )
    doc = translation.meili_serialize()

    assert doc["slug"] == "shipping-policy"
    assert doc["body"] == "Γρήγορη αποστολή παντού."
    assert "<" not in doc["body"]
    searchable = set(ContentPageTranslation.MeiliMeta.searchable_fields)
    assert "title_greeklish" in searchable
    assert "parados" in doc["title_greeklish"].lower()


def test_unpublishing_a_content_page_queues_its_translations_for_removal():
    page = _make_page(is_published=True)
    expected = set(
        ContentPageTranslation.objects.filter(master=page).values_list(
            "pk", flat=True
        )
    )
    assert expected

    with queued_batches() as dispatch:
        page.is_published = False
        page.save()

    queued_pks = {
        pk
        for call in dispatch.call_args_list
        for pk in call.kwargs["kwargs"]["pks"]
    }
    assert queued_pks == expected


def test_an_unpublished_translation_document_is_deleted_by_the_index_task():
    page = _make_page(is_published=False)
    translation = ContentPageTranslation.objects.get(
        master=page, language_code="el"
    )
    assert translation.meili_filter() is False

    mock_index = MagicMock()
    mock_index.delete_document.return_value = MagicMock(task_uid=1)
    mock_client = MagicMock()
    mock_client.get_index.return_value = mock_index
    mock_client.wait_for_task.return_value = MagicMock(status="succeeded")

    with patch.object(meili_client, "client", mock_client):
        result = index_document_task(
            translation._meta.app_label,
            translation._meta.model_name,
            translation.pk,
        )

    assert result["status"] == "removed"
    assert result["reason"] == "filtered_out"
    mock_index.delete_document.assert_called_once()
    mock_index.add_documents.assert_not_called()


def test_going_live_queues_its_translations():
    page = _make_page(is_published=True)
    expected = set(
        ContentPageTranslation.objects.filter(master=page).values_list(
            "pk", flat=True
        )
    )
    assert expected

    with queued_batches() as dispatch:
        went_live.send(sender=ContentPage, instance=page)

    queued_pks = {
        pk
        for call in dispatch.call_args_list
        for pk in call.kwargs["kwargs"]["pks"]
    }
    assert queued_pks == expected


@override_settings(DEBUG=False)
def test_deleting_a_published_content_page_removes_its_documents():
    page = _make_page(is_published=True)
    expected = set(
        ContentPageTranslation.objects.filter(master=page).values_list(
            "pk", flat=True
        )
    )
    assert expected

    online = {**settings.MEILISEARCH, "OFFLINE": False, "ASYNC_INDEXING": True}
    with (
        override_settings(MEILISEARCH=online),
        patch(
            "meili.tasks.delete_document_task.apply_async"
        ) as delete_dispatch,
    ):
        page.delete()

    deleted_pks = {
        call.kwargs["kwargs"]["document_pk"]
        for call in delete_dispatch.call_args_list
    }
    assert deleted_pks == {str(pk) for pk in expected}


def test_another_models_instance_going_live_queues_nothing():
    post = BlogPostFactory(is_published=True)

    with queued_batches() as dispatch:
        went_live.send(sender=ContentPage, instance=post)

    dispatch.assert_not_called()
