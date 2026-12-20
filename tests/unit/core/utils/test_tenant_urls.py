"""Tests for ``core.utils.tenant_urls``.

The helpers read ``connection.tenant`` (set by
``django_tenants.TenantMainMiddleware`` in production and by
``TenantTask.__call__`` in Celery). Callers use them in place of
``settings.NUXT_BASE_URL`` so outbound emails / push notifications /
WebSocket link-backs resolve to the requesting tenant's domain.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings
from django_tenants.postgresql_backend.base import FakeTenant
from django_tenants.utils import get_public_schema_name

from core.utils.tenant_urls import (
    STOREFRONT_DEFAULT_LOCALE,
    STOREFRONT_LOCALES,
    derive_api_domain,
    get_tenant_api_base_url,
    get_tenant_assets_base_url,
    get_tenant_base_url,
    get_tenant_frontend_url,
    get_tenant_media_image_url,
    get_tenant_static_base_url,
    localize_storefront_url,
    storefront_locale_prefix,
    storefront_path,
    tenant_storefront_locales,
)
from tenant.models import TenantDomain
from tests.utils.staff import store_tenant


def _fake_tenant(primary_domain: str, schema_name: str = "tenant_a"):
    """Build the minimum tenant shape the helpers touch."""
    primary_domain_obj = SimpleNamespace(domain=primary_domain)
    domains_qs = MagicMock()
    domains_qs.filter.return_value.first.return_value = primary_domain_obj
    return SimpleNamespace(schema_name=schema_name, domains=domains_qs)


def _fake_tenant_with_rows(
    rows: list[tuple[str, bool]], schema_name="tenant_a"
):
    """Build a tenant whose ``.domains`` manager answers the filter
    shapes ``get_tenant_api_base_url`` issues — ``domain__istartswith``
    and ``is_primary=True`` — backed by a real (small) list instead of a
    single canned MagicMock return value. The prefix lookup iterates its
    result, so the ordered queryset is iterable too.

    ``rows`` is a list of ``(domain, is_primary)`` tuples.
    """
    domain_objs = [SimpleNamespace(domain=d, is_primary=p) for d, p in rows]

    def _filter(**kwargs):
        results = list(domain_objs)
        if "domain__istartswith" in kwargs:
            prefix = kwargs["domain__istartswith"].lower()
            results = [
                r for r in results if r.domain.lower().startswith(prefix)
            ]
        if "is_primary" in kwargs:
            results = [
                r for r in results if r.is_primary == kwargs["is_primary"]
            ]

        filtered = MagicMock()
        filtered.first.return_value = results[0] if results else None
        ordered = MagicMock()
        # Real query orders by -is_primary; mirror that so a primary
        # "api" row wins over a non-primary one when both match.
        ordered_results = sorted(
            results, key=lambda r: r.is_primary, reverse=True
        )
        ordered.first.return_value = (
            ordered_results[0] if ordered_results else None
        )
        # The prefix lookup ITERATES the ordered queryset (it needs every
        # candidate so it can require a separator after the prefix — see
        # ``_has_prefix_boundary``), so the double has to be iterable and
        # not just answer .first().
        ordered.__iter__ = lambda _self: iter(ordered_results)
        filtered.order_by.return_value = ordered
        return filtered

    domains_qs = MagicMock()
    domains_qs.filter.side_effect = _filter
    return SimpleNamespace(schema_name=schema_name, domains=domains_qs)


class TestGetTenantBaseUrl:
    def test_uses_tenant_primary_domain(self, bind_tenant):
        bind_tenant(_fake_tenant(primary_domain="tenant-b.com"))
        assert get_tenant_base_url() == "https://tenant-b.com"

    @override_settings(NUXT_BASE_URL="https://fallback.example")
    def test_fallback_to_settings_when_no_tenant(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_base_url() == "https://fallback.example"

    @override_settings(NUXT_BASE_URL="https://fallback.example/")
    def test_fallback_strips_trailing_slash(self, bind_tenant):
        bind_tenant(None)
        # Trailing slash on NUXT_BASE_URL is idempotent — rstrip in the
        # helper prevents `//path` when the caller concatenates.
        assert get_tenant_base_url() == "https://fallback.example"

    def test_fallback_to_settings_when_no_primary_domain(self, bind_tenant):
        tenant = SimpleNamespace(schema_name="tenant_a")
        domains_qs = MagicMock()
        domains_qs.filter.return_value.first.return_value = None
        tenant.domains = domains_qs
        bind_tenant(tenant)

        with override_settings(NUXT_BASE_URL="https://fallback.example"):
            assert get_tenant_base_url() == "https://fallback.example"


def _locale_tenant(
    primary_domain: str = "webside.gr",
    *,
    default_locale: str = "el",
    available_locales: list[str] | None = None,
):
    """A fake tenant carrying the two fields the locale rule reads."""
    tenant = _fake_tenant(primary_domain=primary_domain)
    tenant.default_locale = default_locale
    tenant.available_locales = (
        ["el", "en"] if available_locales is None else available_locales
    )
    return tenant


class TestGetTenantFrontendUrl:
    def test_prepends_leading_slash_when_missing(self, bind_tenant):
        bind_tenant(_locale_tenant())
        assert (
            get_tenant_frontend_url("account/orders/42", language="el")
            == "https://webside.gr/account/orders/42"
        )

    def test_respects_leading_slash_when_present(self, bind_tenant):
        bind_tenant(_locale_tenant())
        assert (
            get_tenant_frontend_url("/account/orders/42", language="el")
            == "https://webside.gr/account/orders/42"
        )

    def test_empty_path_returns_base_url(self, bind_tenant):
        bind_tenant(_locale_tenant())
        assert (
            get_tenant_frontend_url("", language="el") == "https://webside.gr"
        )

    def test_empty_path_in_a_prefixed_locale_is_its_home_page(
        self, bind_tenant
    ):
        bind_tenant(_locale_tenant())
        assert (
            get_tenant_frontend_url("", language="en")
            == "https://webside.gr/en"
        )

    def test_switches_tenants_per_call(self, bind_tenant):
        bind_tenant(_locale_tenant(primary_domain="tenant-a.example"))
        first = get_tenant_frontend_url("/cart", language="el")
        assert first == "https://tenant-a.example/cart"

        bind_tenant(_locale_tenant(primary_domain="tenant-b.example"))
        second = get_tenant_frontend_url("/cart", language="el")
        assert second == "https://tenant-b.example/cart"


class TestStorefrontLocalePrefix:
    """The storefront's ``prefix_except_default`` URLs, gated by the
    tenant's served locales (``tenantAllowedLocales`` on the Nuxt side).
    """

    def test_served_locale_gets_its_prefix(self, bind_tenant):
        bind_tenant(_locale_tenant(available_locales=["el", "en"]))
        assert (
            get_tenant_frontend_url("/products/1/x", language="en")
            == "https://webside.gr/en/products/1/x"
        )

    def test_locale_the_tenant_does_not_serve_gets_no_prefix(self, bind_tenant):
        # /en would 404 on a Greek-only store (locale-available.global.ts).
        bind_tenant(_locale_tenant(available_locales=["el"]))
        assert (
            get_tenant_frontend_url("/products/1/x", language="en")
            == "https://webside.gr/products/1/x"
        )

    def test_unprefixed_locale_never_gets_a_prefix(self, bind_tenant):
        bind_tenant(_locale_tenant(available_locales=["el", "en"]))
        assert (
            get_tenant_frontend_url("/products/1/x", language="el")
            == "https://webside.gr/products/1/x"
        )

    @override_settings(LANGUAGE_CODE="en")
    def test_unprefixed_locale_is_the_storefront_build_constant(
        self, bind_tenant
    ):
        # The storefront's DEFAULT_LOCALE is fixed at build time, so an env
        # override of Django's LANGUAGE_CODE must not move the prefix.
        assert STOREFRONT_DEFAULT_LOCALE == "el"
        bind_tenant(_locale_tenant(available_locales=["el", "en"]))
        assert (
            get_tenant_frontend_url("/cart", language="en")
            == "https://webside.gr/en/cart"
        )
        assert (
            get_tenant_frontend_url("/cart", language="el")
            == "https://webside.gr/cart"
        )

    def test_empty_available_locales_means_only_the_default(self, bind_tenant):
        bind_tenant(_locale_tenant(default_locale="el", available_locales=[]))
        assert (
            get_tenant_frontend_url("/cart", language="en")
            == "https://webside.gr/cart"
        )

    def test_empty_available_locales_serves_a_non_greek_default(
        self, bind_tenant
    ):
        # An English-only store: its pages are the /en ones, because the
        # storefront's unprefixed locale is el at build time.
        bind_tenant(_locale_tenant(default_locale="en", available_locales=[]))
        assert (
            get_tenant_frontend_url("/cart", language="en")
            == "https://webside.gr/en/cart"
        )

    def test_code_the_storefront_does_not_support_gets_no_prefix(
        self, bind_tenant
    ):
        bind_tenant(_locale_tenant(available_locales=["el", "en"]))
        assert (
            get_tenant_frontend_url("/cart", language="fr")
            == "https://webside.gr/cart"
        )

    @override_settings(NUXT_BASE_URL="https://platform.example")
    def test_no_tenant_serves_every_storefront_locale(self, bind_tenant):
        bind_tenant(None)
        assert (
            get_tenant_frontend_url("/cart", language="en")
            == "https://platform.example/en/cart"
        )

    def test_served_locales_mirror_tenant_allowed_locales(self):
        assert tenant_storefront_locales(None) == STOREFRONT_LOCALES
        assert tenant_storefront_locales(
            SimpleNamespace(default_locale="el", available_locales=["en", "de"])
        ) == ("en",)
        assert tenant_storefront_locales(
            SimpleNamespace(default_locale="el", available_locales=[])
        ) == ("el",)
        # A tenant that declares nothing the storefront can route is served
        # the unprefixed default only, never every locale: "empty means
        # single-language" holds whatever the stored default says.
        assert tenant_storefront_locales(
            SimpleNamespace(default_locale="de", available_locales=[])
        ) == (STOREFRONT_DEFAULT_LOCALE,)
        assert tenant_storefront_locales(
            SimpleNamespace(default_locale="de", available_locales=["de"])
        ) == (STOREFRONT_DEFAULT_LOCALE,)

    def test_public_schema_context_serves_every_locale(self, bind_tenant):
        # A public-schema TenantTask runs under schema_context("public"),
        # which binds a bare FakeTenant: that is the platform, not a store.
        bind_tenant(FakeTenant(schema_name=get_public_schema_name()))
        assert get_tenant_frontend_url("/cart", language="en").endswith(
            "/en/cart"
        )

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("available_locales", "english_link"),
        [(["el"], "/cart"), (["el", "en"], "/en/cart")],
    )
    def test_store_schema_context_builds_for_the_store_row(
        self, bind_tenant, available_locales, english_link
    ):
        # The order signals' on_commit dispatch and commands run under
        # schema_context("<store>"), which binds a FakeTenant: the link is
        # the store's — its host, its locales — not the platform's.
        store = store_tenant(
            "locale_store",
            default_locale="el",
            available_locales=available_locales,
        )
        TenantDomain.objects.create(
            domain="locale-store.example", tenant=store, is_primary=True
        )
        bind_tenant(FakeTenant(schema_name="locale_store"))
        assert (
            get_tenant_frontend_url("/cart", language="en")
            == f"https://locale-store.example{english_link}"
        )

    def test_prefix_is_empty_or_the_code(self):
        tenant = SimpleNamespace(
            default_locale="el", available_locales=["el", "en"]
        )
        assert storefront_locale_prefix(tenant, "en") == "/en"
        assert storefront_locale_prefix(tenant, "el") == ""


class TestLocalizeStorefrontUrl:
    def test_inserts_the_prefix_before_the_path(self, bind_tenant):
        bind_tenant(_locale_tenant())
        assert (
            localize_storefront_url(
                "https://webside.gr/account/password/reset/key/abc?x=1",
                language="en",
            )
            == "https://webside.gr/en/account/password/reset/key/abc?x=1"
        )

    def test_leaves_the_unprefixed_locale_alone(self, bind_tenant):
        bind_tenant(_locale_tenant())
        url = "https://webside.gr/account/signup"
        assert localize_storefront_url(url, language="el") == url

    def test_leaves_a_locale_the_tenant_does_not_serve_alone(self, bind_tenant):
        bind_tenant(_locale_tenant(available_locales=["el"]))
        url = "https://webside.gr/account/signup"
        assert localize_storefront_url(url, language="en") == url


class TestGetTenantApiBaseUrl:
    """Unlike ``get_tenant_base_url`` (storefront), this resolves the
    tenant's API origin for links with no Nuxt proxy in front of them
    (e.g. newsletter unsubscribe / subscription confirmation)."""

    def test_prefers_explicit_api_domain_row(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("api.webside.gr", False),
                ]
            )
        )
        assert get_tenant_api_base_url() == "https://api.webside.gr"

    def test_matches_non_dotted_api_prefix(self, bind_tenant):
        # Staging convention: "api-staging.webside.gr" — starts with
        # "api" but not "api.".
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("api-staging.webside.gr", False),
                ]
            )
        )
        assert get_tenant_api_base_url() == "https://api-staging.webside.gr"

    def test_falls_back_to_derived_api_subdomain(self, bind_tenant):
        # No explicit "api*" row at all — derive from the primary domain.
        bind_tenant(_fake_tenant_with_rows([("tenant-b.com", True)]))
        assert get_tenant_api_base_url() == "https://api.tenant-b.com"

    @override_settings(API_BASE_URL="https://fallback-api.example")
    def test_falls_back_to_settings_when_no_tenant(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_api_base_url() == "https://fallback-api.example"

    @override_settings(API_BASE_URL="https://fallback-api.example/")
    def test_fallback_strips_trailing_slash(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_api_base_url() == "https://fallback-api.example"

    @override_settings(API_BASE_URL="https://fallback-api.example")
    def test_falls_back_when_no_domains_at_all(self, bind_tenant):
        bind_tenant(_fake_tenant_with_rows([]))
        assert get_tenant_api_base_url() == "https://fallback-api.example"

    def test_switches_tenants_per_call(self, bind_tenant):
        bind_tenant(_fake_tenant_with_rows([("tenant-a.example", True)]))
        first = get_tenant_api_base_url()
        assert first == "https://api.tenant-a.example"

        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("tenant-b.example", True),
                    ("api.tenant-b.example", False),
                ]
            )
        )
        second = get_tenant_api_base_url()
        assert second == "https://api.tenant-b.example"


class TestGetTenantAssetsBaseUrl:
    """Media/image-processing origin — mirrors ``get_tenant_api_base_url``
    with the ``assets.`` prefix. Unlike the merchant CREDENTIAL helpers,
    this one DOES fall back to ``settings.MEDIA_STREAM_BASE_URL`` for
    the no-tenant case — it's platform infrastructure, not a secret."""

    def test_prefers_explicit_assets_domain_row(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("assets.webside.gr", False),
                ]
            )
        )
        assert get_tenant_assets_base_url() == "https://assets.webside.gr"

    @override_settings(MEDIA_STREAM_BASE_URL="https://platform-media.example")
    def test_no_explicit_row_uses_platform_origin(self, bind_tenant):
        # Asset hosts do NOT derive from the primary domain: the media
        # service is platform infrastructure (tenancy enforced at the
        # path level), so a tenant without a dedicated assets* row
        # shares the platform origin. A derived assets.<primary> host
        # pointed at DNS that need not exist (observed live on staging).
        bind_tenant(_fake_tenant_with_rows([("tenant-b.com", True)]))
        assert get_tenant_assets_base_url() == "https://platform-media.example"

    @override_settings(MEDIA_STREAM_BASE_URL="https://fallback-media.example")
    def test_falls_back_to_settings_when_no_tenant(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_assets_base_url() == "https://fallback-media.example"

    @override_settings(MEDIA_STREAM_BASE_URL="https://fallback-media.example/")
    def test_fallback_strips_trailing_slash(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_assets_base_url() == "https://fallback-media.example"

    @override_settings(MEDIA_STREAM_BASE_URL="https://fallback-media.example")
    def test_falls_back_when_no_domains_at_all(self, bind_tenant):
        bind_tenant(_fake_tenant_with_rows([]))
        assert get_tenant_assets_base_url() == "https://fallback-media.example"


class TestGetTenantStaticBaseUrl:
    """Static-file origin — mirrors ``get_tenant_api_base_url`` with the
    ``static.`` prefix. Falls back to ``settings.STATIC_BASE_URL`` for
    the no-tenant case (platform infrastructure, not a secret)."""

    def test_prefers_explicit_static_domain_row(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("static.webside.gr", False),
                ]
            )
        )
        assert get_tenant_static_base_url() == "https://static.webside.gr"

    @override_settings(STATIC_BASE_URL="https://platform-static.example")
    def test_no_explicit_row_uses_platform_origin(self, bind_tenant):
        bind_tenant(_fake_tenant_with_rows([("tenant-b.com", True)]))
        assert get_tenant_static_base_url() == "https://platform-static.example"

    @override_settings(STATIC_BASE_URL="https://fallback-static.example")
    def test_falls_back_to_settings_when_no_tenant(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_static_base_url() == "https://fallback-static.example"

    @override_settings(STATIC_BASE_URL="https://fallback-static.example/")
    def test_fallback_strips_trailing_slash(self, bind_tenant):
        bind_tenant(None)
        assert get_tenant_static_base_url() == "https://fallback-static.example"

    @override_settings(STATIC_BASE_URL="https://fallback-static.example")
    def test_falls_back_when_no_domains_at_all(self, bind_tenant):
        bind_tenant(_fake_tenant_with_rows([]))
        assert get_tenant_static_base_url() == "https://fallback-static.example"


class TestPrefixRequiresASeparator:
    """``istartswith`` alone matched any domain beginning with those
    letters, so a tenant whose own storefront is ``apiary.gr`` resolved
    that domain as its API host — and every link, WebSocket URL and CSP
    entry built from it pointed at the storefront instead."""

    def test_bare_prefix_match_is_not_treated_as_the_service_host(
        self, bind_tenant
    ):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("apiary.gr", True),
                ]
            )
        )
        # Falls through to the derived form rather than claiming
        # apiary.gr is the API host.
        assert get_tenant_api_base_url() == "https://api.apiary.gr"

    def test_static_prefix_needs_a_separator_too(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("staticshop.com", True),
                ]
            )
        )
        # No explicit static* row, and assets/static do NOT derive —
        # a white-label origin is an opt-in, so this is the platform one.
        assert get_tenant_static_base_url() != "https://staticshop.com"

    def test_both_real_separators_still_match(self, bind_tenant):
        # Production uses a dot, staging uses a dash.
        for host in ("api.example.gr", "api-staging.example.gr"):
            bind_tenant(
                _fake_tenant_with_rows([("example.gr", True), (host, False)])
            )
            assert get_tenant_api_base_url() == f"https://{host}"


class TestStorefrontPath:
    """The locale-neutral link an in-app notification stores."""

    @pytest.mark.parametrize(
        "path",
        [
            "/",
            "/account/orders/42",
            "/products/7/slug",
            "/account/settings/privacy?export=abc",
            "/blog/post/1/x#blog-post-comments",
            "/english-guide",  # a segment that merely starts with a code
        ],
    )
    def test_accepts_neutral_paths(self, path):
        assert storefront_path(path) == path

    @pytest.mark.parametrize(
        "path",
        [
            "",
            "account/orders/42",
            "https://webside.gr/account/orders/42",
            "//evil.example/x",
            "/account/orders/ 42",
            "/account/orders/42\n",
            "/en",
            "/en/account/orders/42",
            "/el/account/orders/42",
            "/en?x=1",
        ],
    )
    def test_rejects_everything_else(self, path):
        with pytest.raises(ValidationError):
            storefront_path(path)


class TestDeriveApiDomain:
    """A store on a platform hostname gets a FIRST-level API host, so the
    zone's Universal SSL wildcard covers it and Cloudflare can proxy it."""

    @pytest.mark.parametrize(
        ("primary", "expected"),
        [
            ("demo.grooveshop.space", "api-demo.grooveshop.space"),
            ("acme-shop.grooveshop.space", "api-acme-shop.grooveshop.space"),
            ("a.b.grooveshop.space", "api-a-b.grooveshop.space"),
            ("webside.gr", "api.webside.gr"),
            ("shop.com.gr", "api.shop.com.gr"),
            # A lookalike that merely ends with the zone's letters.
            ("notgrooveshop.space", "api.notgrooveshop.space"),
        ],
    )
    def test_convention(self, settings, primary, expected):
        settings.CLOUDFLARE_PLATFORM_ZONE_NAME = "grooveshop.space"
        assert derive_api_domain(primary) == expected

    def test_without_a_platform_zone_every_store_gets_api_dot(self, settings):
        settings.CLOUDFLARE_PLATFORM_ZONE_NAME = ""
        assert derive_api_domain("demo.grooveshop.space") == (
            "api.demo.grooveshop.space"
        )


class TestGetTenantMediaImageUrl:
    """Absolute media-stream rendition URL for an upload path: tenant's own
    assets host when provisioned, else the platform origin."""

    def test_builds_rendition_url_on_tenant_assets_host(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("assets.webside.gr", False),
                ]
            )
        )
        assert (
            get_tenant_media_image_url(
                "media/webside/uploads/products/earbuds.jpg"
            )
            == "https://assets.webside.gr/media_stream-image/"
            "media/webside/uploads/products/earbuds.jpg/"
            "128/128/contain/center/%23FFFFFF/0/85.jpeg"
        )

    @override_settings(MEDIA_STREAM_BASE_URL="https://assets.grooveshop.space")
    def test_builds_rendition_url_on_platform_origin_without_own_host(
        self, bind_tenant
    ):
        bind_tenant(_fake_tenant_with_rows([("tenant-b.example", True)]))
        assert (
            get_tenant_media_image_url(
                "media/tenant_b/uploads/products/mug.png"
            )
            == "https://assets.grooveshop.space/media_stream-image/"
            "media/tenant_b/uploads/products/mug.png/"
            "128/128/contain/center/%23FFFFFF/0/85.jpeg"
        )

    def test_strips_leading_slash_and_encodes_segments_once(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("assets.webside.gr", False),
                ]
            )
        )
        expected = (
            "https://assets.webside.gr/media_stream-image/"
            "media/webside/uploads/products/my%20photo.jpg/"
            "128/128/contain/center/%23FFFFFF/0/85.jpeg"
        )
        assert (
            get_tenant_media_image_url(
                "/media/webside/uploads/products/my photo.jpg"
            )
            == expected
        )
        assert (
            get_tenant_media_image_url(
                "media/webside/uploads/products/my%20photo.jpg"
            )
            == expected
        )

    def test_returns_none_for_empty_path(self, bind_tenant):
        bind_tenant(
            _fake_tenant_with_rows(
                [
                    ("webside.gr", True),
                    ("assets.webside.gr", False),
                ]
            )
        )
        assert get_tenant_media_image_url("") is None
        assert get_tenant_media_image_url("/") is None
