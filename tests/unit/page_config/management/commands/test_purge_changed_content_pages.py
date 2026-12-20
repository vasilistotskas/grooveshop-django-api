"""A Django release that changes what a content page serves purges its cache.

``page_config.models.served_text`` expands generated blocks from code
tables (``page_config.legal_disclosures``), so a release can change a
page's served body and ``content_hash`` with no store write firing a
purge. ``manage.py purge_changed_content_pages`` compares each store's
served versions against the last map recorded in that store's cache and
purges ``ContentPage``'s surfaces in-process whenever they differ.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

import pytest
import requests
from django.core.cache import cache
from django.core.cache.backends.redis import RedisCache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.test import override_settings
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context
from redis.exceptions import ConnectionError as RedisConnectionError

from core.cache.models import CachePurgeLog
from core.cache.registry import get_surface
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
from tenant.models import Tenant, TenantDomain
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db

CONTENT_PAGE_SURFACES = ["page_config", "sitemap_seo"]


def _store(schema_name: str, **kwargs) -> Tenant:
    tenant = store_tenant(schema_name, **kwargs)
    TenantDomain.objects.create(
        domain=f"{tenant.slug}.example", tenant=tenant, is_primary=True
    )
    return tenant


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


def _expected_nuxt_calls(schema_name: str) -> list[tuple[str, list[str]]]:
    host = f"{schema_name.replace('_', '-')}.example"
    return [
        (host, list(get_surface(code).nuxt_patterns))
        for code in CONTENT_PAGE_SURFACES
    ]


@contextmanager
def _patch_nuxt_post(*, fail_surface: str | None = None):
    """Patch Nuxt's HTTP boundary and record each ``(host, patterns)`` sent."""
    fail_patterns = (
        list(get_surface(fail_surface).nuxt_patterns) if fail_surface else None
    )
    posted: list[tuple[str, list[str]]] = []

    def _fake_post(_endpoint, json=None, headers=None, timeout=None):
        posted.append((json["host"], json["patterns"]))
        if fail_patterns is not None and json["patterns"] == fail_patterns:
            raise requests.ConnectionError("nuxt down")
        response = Mock()
        response.raise_for_status = Mock()
        response.json = Mock(
            return_value={"matched": 1, "deleted": 1, "blocked": 0}
        )
        return response

    with patch("core.cache.nuxt.requests.post", side_effect=_fake_post):
        yield posted


@pytest.fixture(autouse=True)
def _clean_stores_and_cache(settings):
    """Start each test with only the stores it creates and a clean cache."""
    settings.NUXT_INTERNAL_BASE_URL = "http://frontend-nuxt:3000"
    settings.NUXT_CACHE_PURGE_TOKEN = "test-purge-token"
    settings.CLOUDFLARE_PLATFORM_ZONE_ID = ""
    settings.CLOUDFLARE_PLATFORM_API_TOKEN = ""
    settings.CLOUDFLARE_PLATFORM_ZONE_NAME = ""
    Tenant.objects.exclude(schema_name=get_public_schema_name()).delete()
    CachePurgeLog.objects.all().delete()
    cache.clear()
    yield
    cache.clear()


@override_settings(DISABLE_CACHE=False)
def test_a_store_with_no_record_purges_and_writes_the_record():
    _store("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Οι όροι.</p>")
    _text(page, "en", "Terms", "<p>The terms.</p>")
    expected = {
        "terms:el": legal_text_hash("Όροι", "<p>Οι όροι.</p>"),
        "terms:en": legal_text_hash("Terms", "<p>The terms.</p>"),
    }

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert lines == ["shop_a: purged (no record)"]
    assert _cached_versions("shop_a") == expected
    assert posted == _expected_nuxt_calls("shop_a")
    assert list(
        CachePurgeLog.objects.values_list("schema_name", "surfaces")
    ) == [("shop_a", CONTENT_PAGE_SURFACES)]


@override_settings(DISABLE_CACHE=False)
def test_running_twice_with_nothing_changed_purges_nothing():
    _store("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Οι όροι.</p>")
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Οι όροι.</p>")}

    with _patch_nuxt_post():
        _run_command()

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert lines == ["shop_a: unchanged"]
    assert _cached_versions("shop_a") == expected
    assert posted == []


@override_settings(DISABLE_CACHE=False)
def test_a_served_text_changed_without_a_signal_purges():
    _store("shop_a")
    page = _page("terms")
    translation = _text(page, "el", "Όροι", "<p>Πρώτη έκδοση.</p>")

    with _patch_nuxt_post():
        _run_command()

    ContentPageTranslation.objects.filter(pk=translation.pk).update(
        body="<p>Νέα έκδοση.</p>"
    )
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Νέα έκδοση.</p>")}

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert lines == ["shop_a: purged (pages changed: 1)"]
    assert _cached_versions("shop_a") == expected
    assert posted == _expected_nuxt_calls("shop_a")


@override_settings(DISABLE_CACHE=False)
def test_every_changed_translation_of_a_page_counts_as_one_page():
    _store("shop_a")
    page = _page("terms")
    greek = _text(page, "el", "Όροι", "<p>Πρώτη έκδοση.</p>")
    english = _text(page, "en", "Terms", "<p>First version.</p>")

    with _patch_nuxt_post():
        _run_command()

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

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert lines == ["shop_a: purged (pages changed: 1)"]
    assert _cached_versions("shop_a") == expected
    assert posted == _expected_nuxt_calls("shop_a")


@override_settings(DISABLE_CACHE=False)
def test_two_stores_only_the_changed_one_is_marked(monkeypatch):
    _store("shop_a", ga_tracking_id="")
    _store("shop_b", ga_tracking_id="G-TEST12345")
    page = _page("cookies")
    translation = _text(
        page,
        "en",
        "Cookies",
        legal_disclosures.marker("cookie-services", "Generated"),
    )

    with _patch_nuxt_post():
        first_lines = _run_command()
    assert sorted(first_lines) == [
        "shop_a: purged (no record)",
        "shop_b: purged (no record)",
    ]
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

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert sorted(lines) == [
        "shop_a: unchanged",
        "shop_b: purged (pages changed: 1)",
    ]
    assert posted == _expected_nuxt_calls("shop_b")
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


def _failed_run(*schemas: str) -> tuple[str, str]:
    out, err = StringIO(), StringIO()
    with pytest.raises(CommandError) as failure:
        call_command(
            "purge_changed_content_pages",
            "--all-tenants",
            stdout=out,
            stderr=err,
        )
    assert failure.value.returncode == 1
    assert str(failure.value) == (
        f"Content pages not purged in {len(schemas)} store(s): "
        f"{', '.join(schemas)}. No record was written for them, "
        "so the next run purges them again."
    )
    return out.getvalue(), err.getvalue()


def _check_second_store(first: Tenant, message: str):
    second = _store("shop_b")
    _text(_page(), "en", "Terms", "<p>Terms.</p>")
    with (
        patch.object(
            purge_changed_content_pages.Command,
            "target_stores",
            return_value=[first, second],
        ),
        _patch_nuxt_post() as posted,
    ):
        out, err = _failed_run(first.schema_name)

    assert posted == _expected_nuxt_calls("shop_b")
    assert _cached_versions("shop_b") == {
        "terms:en": legal_text_hash("Terms", "<p>Terms.</p>")
    }
    assert _cached_versions(first.schema_name) is None
    assert err == message
    assert out == (
        f"\n>>> Tenant: {first.schema_name}\n"
        "\n>>> Tenant: shop_b\nshop_b: purged (no record)\n"
    )


@override_settings(DISABLE_CACHE=False)
def test_a_store_without_a_domain_does_not_stop_the_next_purge():
    _check_second_store(
        store_tenant("shop_a"),
        "shop_a: the purge of the cached content pages failed for surfaces: "
        "page_config, sitemap_seo. No record was written, "
        "so the next run purges this store again.\n",
    )


@override_settings(DISABLE_CACHE=False)
def test_a_database_error_in_a_live_store_raises(monkeypatch):
    def fail_in_live_store() -> dict[str, str]:
        if connection.schema_name == "live_store":
            raise DatabaseError("lock timeout")
        return served_content_page_versions()

    monkeypatch.setattr(
        purge_changed_content_pages,
        "served_content_page_versions",
        fail_in_live_store,
    )
    _check_second_store(
        _store("live_store"),
        "live_store: the served content pages could not be read "
        "(DatabaseError: lock timeout). No record was written.\n",
    )


@override_settings(DISABLE_CACHE=False)
def test_a_failed_surface_records_nothing_and_a_rerun_purges():
    _store("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Κείμενο.</p>")
    expected = {"terms:el": legal_text_hash("Όροι", "<p>Κείμενο.</p>")}

    with _patch_nuxt_post(fail_surface="sitemap_seo"):
        out, err = _failed_run("shop_a")

    assert err == (
        "shop_a: the purge of the cached content pages failed for surfaces: "
        "sitemap_seo. No record was written, "
        "so the next run purges this store again.\n"
    )
    assert out == "\n>>> Tenant: shop_a\n"
    assert _cached_versions("shop_a") is None

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert lines == ["shop_a: purged (no record)"]
    assert _cached_versions("shop_a") == expected
    assert posted == _expected_nuxt_calls("shop_a")


@override_settings(DISABLE_CACHE=False)
def test_redis_refusing_during_the_purge_raises_and_records_nothing():
    _store("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Κείμενο.</p>")

    with (
        _patch_nuxt_post() as posted,
        patch.object(
            CustomCache,
            "add",
            side_effect=RedisConnectionError("redis is down"),
        ),
    ):
        out, err = _failed_run("shop_a")

    assert err == (
        "shop_a: the purge of the cached content pages failed "
        "(ConnectionError: redis is down). No record was written, "
        "so the next run purges this store again.\n"
    )
    assert out == "\n>>> Tenant: shop_a\n"
    assert posted == _expected_nuxt_calls("shop_a")
    assert _cached_versions("shop_a") is None


def _refuse_record(operation: str):
    # Fail below CustomCache so the key has to be strict to propagate it.
    original = getattr(RedisCache, operation)

    def refuse(backend, key, *args, **kwargs):
        if key == VERSIONS_CACHE_KEY:
            raise RedisConnectionError("redis is down")
        return original(backend, key, *args, **kwargs)

    return patch.object(RedisCache, operation, refuse)


@override_settings(DISABLE_CACHE=False)
def test_redis_refusing_the_record_write_after_a_clean_purge():
    _store("shop_a")
    with _patch_nuxt_post() as posted, _refuse_record("set"):
        out, err = _failed_run("shop_a")

    assert err == (
        "shop_a: purged, but the record of served versions could not be "
        "written (ConnectionError: redis is down). "
        "The next run purges this store again.\n"
    )
    assert out == "\n>>> Tenant: shop_a\n"
    assert posted == _expected_nuxt_calls("shop_a")
    assert list(
        CachePurgeLog.objects.values_list("schema_name", "surfaces")
    ) == [("shop_a", CONTENT_PAGE_SURFACES)]
    assert _cached_versions("shop_a") is None


@override_settings(DISABLE_CACHE=False)
def test_redis_refusing_the_record_read_prevents_the_purge():
    with (
        patch.object(
            purge_changed_content_pages.Command,
            "target_stores",
            return_value=[_store("shop_a"), _store("shop_b")],
        ),
        _patch_nuxt_post() as posted,
        _refuse_record("get"),
    ):
        out, err = _failed_run("shop_a", "shop_b")

    assert err == (
        "shop_a: the record of served versions could not be read "
        "(ConnectionError: redis is down).\n"
        "shop_b: the record of served versions could not be read "
        "(ConnectionError: redis is down).\n"
    )
    assert out == "\n>>> Tenant: shop_a\n\n>>> Tenant: shop_b\n"
    assert posted == []
    assert list(CachePurgeLog.objects.all()) == []
    assert _cached_versions("shop_a") is None
    assert _cached_versions("shop_b") is None


@override_settings(DISABLE_CACHE=True)
def test_with_caching_disabled_nothing_is_purged_and_nothing_is_recorded():
    _store("shop_a")
    page = _page("terms")
    _text(page, "el", "Όροι", "<p>Κείμενο.</p>")

    with _patch_nuxt_post() as posted:
        lines = _run_command()

    assert lines == ["shop_a: skipped (caching disabled)"]
    assert posted == []
    assert _cached_versions("shop_a") is None
    assert list(CachePurgeLog.objects.all()) == []
