"""A Django release that changes what a content page serves purges its cache.

``page_config.models.served_text`` expands generated blocks from code
tables (``page_config.legal_disclosures``), so a release can change a
page's served body and ``content_hash`` with no store write firing a
purge. ``manage.py purge_changed_content_pages`` compares each store's
served versions against the last map recorded in that store's cache and
marks ``ContentPage`` stale whenever they differ.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, transaction
from django.test import override_settings
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context
from redis.exceptions import ConnectionError as RedisConnectionError

from core.cache import invalidation
from core.cache_backend import CustomCache
from page_config import legal_disclosures
from page_config.management.commands import purge_changed_content_pages
from page_config.management.commands.purge_changed_content_pages import (
    VERSIONS_CACHE_KEY,
)
from page_config.models import (
    ContentPage,
    ContentPageTranslation,
    legal_text_hash,
    served_content_page_versions,
    served_text,
)
from tenant.models import Tenant
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db

APPLY_ASYNC = "core.tasks.invalidate_cache_surfaces_task.apply_async"
CONTENT_PAGE_SURFACES = ["page_config", "sitemap_seo"]


def _page(
    slug: str = "terms",
    *,
    published: bool = True,
    published_at=None,
) -> ContentPage:
    return ContentPage.objects.create(
        slug=slug,
        is_published=published,
        published_at=published_at,
    )


def _text(
    page: ContentPage, language: str, title: str, body: str
) -> ContentPageTranslation:
    return ContentPageTranslation.objects.create(
        master=page, language_code=language, title=title, body=body
    )


def _run_command() -> list[str]:
    """Each store's line, without ``TenantCommandMixin``'s headings."""
    out = StringIO()
    call_command("purge_changed_content_pages", "--all-tenants", stdout=out)
    return [
        line
        for line in out.getvalue().splitlines()
        if line and not line.startswith(">>> Tenant: ")
    ]


def _cached_versions(schema_name: str) -> dict[str, str] | None:
    with schema_context(schema_name):
        return cache.get(VERSIONS_CACHE_KEY)


def _pending_surfaces(schema_name: str) -> list[str]:
    with schema_context(schema_name):
        cache.delete(invalidation._SCHEDULED_KEY)
        surfaces = sorted(
            cache.claim_set(
                invalidation._PENDING_KEY,
                timeout=invalidation._PENDING_TIMEOUT,
            )
        )
        cache.settle_claim(invalidation._PENDING_KEY, surfaces)
        return surfaces


def _queued_schemas(apply_async_mock) -> list[str]:
    return [
        call.kwargs["headers"]["_schema_name"]
        for call in apply_async_mock.call_args_list
    ]


@pytest.fixture(autouse=True)
def _clean_stores_and_cache():
    """Start each test with only the stores it creates and a clean cache."""
    Tenant.objects.exclude(schema_name=get_public_schema_name()).delete()
    cache.clear()
    yield
    cache.clear()


@override_settings(DISABLE_CACHE=False)
def test_a_store_with_no_record_purges_and_writes_the_record():
    store_tenant("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Οι όροι.</p>")
    _text(page, "en", "Terms", "<p>The terms.</p>")
    expected = {
        "terms:el": legal_text_hash("Όροι", "<p>Οι όροι.</p>"),
        "terms:en": legal_text_hash("Terms", "<p>The terms.</p>"),
    }

    with patch(APPLY_ASYNC) as queue:
        lines = _run_command()

    assert lines == ["shop_a: purged (no record)"]
    assert _cached_versions("shop_a") == expected
    assert _queued_schemas(queue) == ["shop_a"]
    assert queue.call_args.kwargs["countdown"] == (
        invalidation.PURGE_DELAY_SECONDS
    )
    assert _pending_surfaces("shop_a") == CONTENT_PAGE_SURFACES


@override_settings(DISABLE_CACHE=False)
def test_running_twice_with_nothing_changed_purges_nothing():
    store_tenant("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Οι όροι.</p>")
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Οι όροι.</p>")}

    with patch(APPLY_ASYNC):
        _run_command()
    _pending_surfaces("shop_a")

    with patch(APPLY_ASYNC) as queue:
        lines = _run_command()

    assert lines == ["shop_a: unchanged"]
    assert _cached_versions("shop_a") == expected
    assert queue.call_count == 0
    assert _pending_surfaces("shop_a") == []


@override_settings(DISABLE_CACHE=False)
def test_a_served_text_changed_without_a_signal_purges():
    store_tenant("shop_a")
    page = _page("terms")
    translation = _text(page, "el", "Όροι", "<p>Πρώτη έκδοση.</p>")

    with patch(APPLY_ASYNC):
        _run_command()
    _pending_surfaces("shop_a")

    ContentPageTranslation.objects.filter(pk=translation.pk).update(
        body="<p>Νέα έκδοση.</p>"
    )
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Νέα έκδοση.</p>")}

    with patch(APPLY_ASYNC) as queue:
        lines = _run_command()

    assert lines == ["shop_a: purged (1 pages changed)"]
    assert _cached_versions("shop_a") == expected
    assert _queued_schemas(queue) == ["shop_a"]
    assert _pending_surfaces("shop_a") == CONTENT_PAGE_SURFACES


@override_settings(DISABLE_CACHE=False)
def test_every_changed_translation_of_a_page_counts_as_one_page():
    store_tenant("shop_a")
    page = _page("terms")
    greek = _text(page, "el", "Όροι", "<p>Πρώτη έκδοση.</p>")
    english = _text(page, "en", "Terms", "<p>First version.</p>")

    with patch(APPLY_ASYNC):
        _run_command()
    _pending_surfaces("shop_a")

    ContentPageTranslation.objects.filter(pk=greek.pk).update(
        body="<p>Νέα έκδοση.</p>"
    )
    ContentPageTranslation.objects.filter(pk=english.pk).update(
        body="<p>New version.</p>"
    )
    expected = {
        "terms:el": legal_text_hash("Όροι", "<p>Νέα έκδοση.</p>"),
        "terms:en": legal_text_hash("Terms", "<p>New version.</p>"),
    }

    with patch(APPLY_ASYNC):
        lines = _run_command()

    assert lines == ["shop_a: purged (1 pages changed)"]
    assert _cached_versions("shop_a") == expected


@override_settings(DISABLE_CACHE=False)
def test_two_stores_only_the_changed_one_is_marked(monkeypatch):
    store_tenant("shop_a", ga_tracking_id="")
    store_tenant("shop_b", ga_tracking_id="G-TEST12345")
    page = _page("cookies")
    translation = _text(
        page,
        "en",
        "Cookies",
        legal_disclosures.marker("cookie-services", "Generated"),
    )

    with patch(APPLY_ASYNC):
        first_lines = _run_command()
    assert sorted(first_lines) == [
        "shop_a: purged (no record)",
        "shop_b: purged (no record)",
    ]
    _pending_surfaces("shop_a")
    _pending_surfaces("shop_b")
    shop_a_before = _cached_versions("shop_a")
    shop_b_before = _cached_versions("shop_b")
    assert shop_a_before != shop_b_before

    updated_ga = replace(
        legal_disclosures.GOOGLE_ANALYTICS, provider="Google Analytics 4"
    )
    updated_services = tuple(
        (fields, updated_ga)
        if service is legal_disclosures.GOOGLE_ANALYTICS
        else (fields, service)
        for fields, service in legal_disclosures.BROWSER_SERVICES
    )
    monkeypatch.setattr(legal_disclosures, "BROWSER_SERVICES", updated_services)

    with schema_context("shop_b"):
        expected_shop_b = {"cookies:en": served_text(translation).content_hash}
    assert expected_shop_b != shop_b_before

    with patch(APPLY_ASYNC) as queue:
        lines = _run_command()

    assert sorted(lines) == [
        "shop_a: unchanged",
        "shop_b: purged (1 pages changed)",
    ]
    assert _queued_schemas(queue) == ["shop_b"]
    assert _pending_surfaces("shop_a") == []
    assert _pending_surfaces("shop_b") == CONTENT_PAGE_SURFACES
    assert _cached_versions("shop_a") == shop_a_before
    assert _cached_versions("shop_b") == expected_shop_b


def test_unpublished_scheduled_and_empty_pages_are_left_out_of_versions():
    published = _page("terms", published=True)
    _text(published, "el", "Όροι", "<p>Κείμενο.</p>")
    _text(published, "en", "Terms", "   ")

    unpublished = _page("draft", published=False)
    _text(unpublished, "el", "Πρόχειρο", "<p>Κρυφό.</p>")

    scheduled = _page(
        "upcoming",
        published=True,
        published_at=timezone.now() + timedelta(days=1),
    )
    _text(scheduled, "el", "Μελλοντικό", "<p>Αργότερα.</p>")

    assert served_content_page_versions() == {
        "terms:el": legal_text_hash("Όροι", "<p>Κείμενο.</p>"),
    }


@pytest.mark.django_db(transaction=True)
@override_settings(DISABLE_CACHE=False)
def test_record_is_written_only_after_the_purge_is_handed_off():
    store_tenant("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Κείμενο.</p>")
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Κείμενο.</p>")}

    with patch(APPLY_ASYNC) as queue:
        with pytest.raises(RuntimeError, match="rollback"):
            with transaction.atomic():
                _run_command()
                assert _cached_versions("shop_a") is None
                assert queue.call_count == 0
                raise RuntimeError("rollback")

        assert _cached_versions("shop_a") is None
        assert queue.call_count == 0

        with transaction.atomic():
            lines = _run_command()
            assert _cached_versions("shop_a") is None
            assert queue.call_count == 0

    assert lines == ["shop_a: purged (no record)"]
    assert _cached_versions("shop_a") == expected
    assert _queued_schemas(queue) == ["shop_a"]
    assert _pending_surfaces("shop_a") == CONTENT_PAGE_SURFACES


@override_settings(DISABLE_CACHE=False)
def test_a_database_error_in_a_live_store_raises(monkeypatch):
    store_tenant("live_store")

    def fail_in_live_store() -> dict[str, str]:
        raise DatabaseError("lock timeout")

    monkeypatch.setattr(
        purge_changed_content_pages,
        "served_content_page_versions",
        fail_in_live_store,
    )

    with pytest.raises(DatabaseError, match="lock timeout"):
        _run_command()

    assert _cached_versions("live_store") is None


@override_settings(DISABLE_CACHE=False)
def test_a_failed_hand_off_records_nothing_and_a_rerun_purges():
    store_tenant("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Κείμενο.</p>")
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Κείμενο.</p>")}
    out = StringIO()

    with (
        patch.object(
            CustomCache,
            "add_to_set",
            side_effect=RedisConnectionError("redis is down"),
        ),
        patch(APPLY_ASYNC) as queue,
        pytest.raises(CommandError) as failure,
    ):
        call_command("purge_changed_content_pages", "--all-tenants", stdout=out)

    assert str(failure.value) == (
        "shop_a: the purge of the cached content pages could not be handed "
        "off (ConnectionError: redis is down). No record was written: run "
        "the command again once Redis answers."
    )
    assert failure.value.returncode == 1
    assert "purged" not in out.getvalue()
    assert queue.call_count == 0
    assert _cached_versions("shop_a") is None

    with patch(APPLY_ASYNC) as queue:
        lines = _run_command()

    assert lines == ["shop_a: purged (no record)"]
    assert _cached_versions("shop_a") == expected
    assert _queued_schemas(queue) == ["shop_a"]
    assert _pending_surfaces("shop_a") == CONTENT_PAGE_SURFACES


@override_settings(DISABLE_CACHE=True)
def test_with_caching_disabled_nothing_is_handed_off_and_the_record_is_kept():
    store_tenant("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Κείμενο.</p>")
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Κείμενο.</p>")}

    with (
        patch.object(
            CustomCache,
            "add_to_set",
            side_effect=RedisConnectionError("redis is down"),
        ) as add_to_set,
        patch(APPLY_ASYNC) as queue,
    ):
        lines = _run_command()

    assert lines == ["shop_a: purged (no record)"]
    assert add_to_set.call_count == 0
    assert queue.call_count == 0
    assert _cached_versions("shop_a") == expected
