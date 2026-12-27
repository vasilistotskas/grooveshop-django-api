"""Contract tests for the demo store's settings, branding and cache purge.

``src/devtools/demo_store/`` is a hand-authored dataset applied to
non-production tenants by ``manage.py seed_demo_store``. Nothing else
type-checks it: a settings row that arms a dangerous toggle or a
published page with a placeholder body fails silently at runtime and
shows up on staging rather than as an error. This file covers the
settings, the content pages, the store's own seeders (locales,
branding, pay ways, the ACP token) and the cache purge; the catalogue
is in ``test_demo_store_catalogue.py``, the reviews in
``test_demo_store_reviews.py``, the command in
``test_seed_demo_store_command.py``, and the demo pages have their own
tests (``test_demo_pages.py``).

They run without a database for everything except the seed functions.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from django.conf import settings as django_settings
from django.db import models
from django.test import TestCase
from django_tenants.utils import get_public_schema_name, schema_context
from djmoney.money import Money
from extra_settings.models import Setting

from devtools import demo_legal, demo_media
from devtools.demo_store import content as store_content
from devtools.demo_store import purge, store
from page_config.legal_documents import LEGAL_DOCUMENT_SLUGS, LEGAL_DOCUMENTS
from pay_way.models import PayWay
from tenant.models import Tenant
from tenant.validators import (
    validate_auth_panel_setting,
    validate_business_hours_setting,
)


def _has_greek(value: object) -> bool:
    """Does any string anywhere in ``value`` carry a Greek letter?

    Greek is the tell because every string in this dataset is authored
    Greek-first; a prop that is a slug, an icon name, a URL or a number
    reads as ASCII and is correctly left alone.
    """
    if isinstance(value, str):
        return any("Ͱ" <= char <= "Ͽ" for char in value)
    if isinstance(value, dict):
        return any(_has_greek(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_greek(item) for item in value)
    return False


class TestSettings(TestCase):
    def test_business_hours_shape_is_valid(self):
        assert validate_business_hours_setting(
            store_content.DEMO_SETTINGS["BUSINESS_HOURS"]
        )

    def test_never_arms_a_dangerous_toggle(self):
        """Three settings must never be switched on by a demo seed.

        myDATA talks to the Greek government's live e-invoicing
        endpoint; ACS dynamic pricing calls the carrier on every
        checkout quote (a guaranteed failure on placeholder
        credentials); live-mode payment flags belong to production
        only.
        """
        forbidden = {
            "MYDATA_ENABLED",
            "MYDATA_AUTO_SUBMIT",
            "ACS_DYNAMIC_PRICING_ENABLED",
        }
        assert not (forbidden & set(store_content.DEMO_SETTINGS))

    def test_carries_no_third_party_credential(self):
        """Secrets are per-environment and never live in the repo."""
        credential_markers = ("_TOKEN", "_SECRET", "_API_KEY", "_PASSWORD")
        for name in store_content.DEMO_SETTINGS:
            assert not any(marker in name for marker in credential_markers), (
                name
            )


class TestAuthPanelSeed(TestCase):
    """The sign-in panel's photo and line on the demo store."""

    @staticmethod
    def _seed_settings():
        def fake_ensure(key: str) -> str:
            return f"uploads/pages/{key}.avif"

        def fake_media_path(key: str) -> str:
            return f"media/demo/uploads/pages/{key}.avif"

        originals = (store_content.ensure_asset, store_content.media_path)
        store_content.ensure_asset, store_content.media_path = (
            fake_ensure,
            fake_media_path,
        )
        try:
            return store.seed_settings()
        finally:
            store_content.ensure_asset, store_content.media_path = originals

    def test_the_photo_is_a_committed_asset(self):
        lock = json.loads(
            (
                Path(demo_media.__file__).resolve().parent
                / "demo_assets"
                / "manifest.lock.json"
            ).read_text(encoding="utf-8")
        )
        assert store_content.AUTH_PANEL_IMAGE in lock

    def test_the_value_passes_the_settings_validator(self):

        self._seed_settings()

        value = Setting.objects.get(name="AUTH_PANEL").value
        assert validate_auth_panel_setting(value)
        assert value["imageUrl"] == "media/demo/uploads/pages/hero-audio.avif"
        assert value["tagline"] == store_content.AUTH_PANEL_TAGLINE["el"]
        assert value["i18n"] == {
            "en": {"tagline": store_content.AUTH_PANEL_TAGLINE["en"]}
        }

    def test_a_second_run_changes_nothing(self):

        self._seed_settings()
        first = Setting.objects.get(name="AUTH_PANEL").value
        report = self._seed_settings()
        assert Setting.objects.get(name="AUTH_PANEL").value == first
        assert not report.get("updated"), report


class TestContentPages(TestCase):
    def test_publishes_exactly_the_slugs_a_showcase_has_to_carry(self):
        """Four, and each for its own reason.

        ``faq``, ``shipping-info`` and ``ai-ready`` have no hardcoded
        equivalent — `/info/<slug>` is the only route that renders
        them. ``ai-ready`` is the agent-commerce page the footer's
        trust badge points at once agent commerce is on.
        ``return-policy`` does — `/return-policy` IS this row — but
        provisioning seeds it unpublished, as a prompt only a merchant
        can answer, so on a store with no merchant the route answered
        404 while the footer and the FAQ both linked to it (verified on
        demo-staging AND staging.webside.gr, 2026-09-19).

        ``about`` stays out: `/about` is a PageLayout page with its own
        content, and the footer's LEGAL_PAGE_SLUGS dedup does not cover
        that slug, so publishing this row would put two indexable
        copies of it on the site. ``terms``/``privacy``/``cookies`` stay
        out because provisioning already publishes them with the
        platform's own text.
        """
        assert set(store_content.CONTENT_PAGES) == {
            "faq",
            "shipping-info",
            "return-policy",
            "ai-ready",
        }

    def test_the_returns_page_is_linked_from_both_faq_bodies(self):
        """A 404 behind a link in the FAQ is how this was found."""
        faq = store_content.CONTENT_PAGES["faq"]
        for key in ("body", "body_en"):
            assert "/return-policy" in faq[key]

    def test_bodies_replace_the_placeholder(self):
        for slug, content in store_content.CONTENT_PAGES.items():
            assert not content["body"].startswith(
                store_content.PLACEHOLDER_BODY_PREFIX
            ), slug
            assert content["title"], slug
            assert content["seo_description"], slug
            assert content["seo_title_en"], slug
            assert content["seo_description_en"], slug
            assert not _has_greek(content["seo_title_en"]), slug
            assert not _has_greek(content["seo_description_en"]), slug

    def test_every_seeded_content_page_carries_english(self):
        """A nav link to one of these renders the PAGE's title."""
        for slug, content in store_content.CONTENT_PAGES.items():
            with self.subTest(slug=slug):
                self.assertTrue(content.get("title_en"))
                self.assertTrue(content.get("body_en"))
                self.assertFalse(
                    any(
                        "\u0370" <= ch <= "\u03ff" for ch in content["title_en"]
                    ),
                    "the English title still has Greek in it",
                )


class TestSeedFunctions(TestCase):
    """The two DB-touching behaviours worth pinning."""

    def test_acp_token_is_not_rotated_when_one_exists(self):
        """Rotating would silently break an already-enrolled agent
        platform.
        """

        class FakeTenant:
            acp_bearer_token = "existing-token"

            def save(self, **kwargs):  # pragma: no cover - must not run
                raise AssertionError("should not rewrite an existing token")

        tenant = FakeTenant()
        report = store.ensure_acp_token(tenant)
        assert report == {"unchanged": 1}
        assert tenant.acp_bearer_token == "existing-token"

    def test_acp_token_is_minted_when_absent(self):
        saved: list[list[str]] = []

        class FakeTenant:
            acp_bearer_token = ""

            def save(self, **kwargs):
                saved.append(kwargs.get("update_fields", []))

        tenant = FakeTenant()
        report = store.ensure_acp_token(tenant)
        assert report == {"minted": 1}
        assert tenant.acp_bearer_token.startswith("acp_demo_")
        assert saved == [["acp_bearer_token"]]


class TestBranding:
    """`seed_branding` gives the demo store its favicon and logo on its OWN host.

    Without one the storefront answers `/favicon.ico` with a 404 by
    design, which every browser logs and Lighthouse reports. The URL has
    to follow the demo tenant's primary domain, so staging and
    production each point at themselves.
    """

    @staticmethod
    def _favicon_url(tenant) -> str:
        # Tenant rows live in the public schema; the test is bound to the
        # tenant's, exactly as the seeder runs.

        with schema_context(get_public_schema_name()):
            return type(tenant).objects.get(pk=tenant.pk).favicon_url

    def test_points_the_favicon_at_the_primary_domain(self, demo_tenant):
        assert store.seed_branding() == {"updated": 5}

        assert (
            self._favicon_url(demo_tenant)
            == "https://demo.example.test/img/tenants/demo/favicon-512x512.png"
        )

    def test_points_both_logos_at_the_primary_domain(self, demo_tenant):

        store.seed_branding()

        with schema_context(get_public_schema_name()):
            stored = type(demo_tenant).objects.get(pk=demo_tenant.pk)
        assert stored.logo_light_url == (
            "https://demo.example.test/img/tenants/demo/logo-light.png"
        )
        assert stored.logo_dark_url == (
            "https://demo.example.test/img/tenants/demo/logo-dark.png"
        )

    def test_gives_the_store_its_line(self, demo_tenant):

        store.seed_branding()

        with schema_context(get_public_schema_name()):
            stored = type(demo_tenant).objects.get(pk=demo_tenant.pk)
        assert stored.store_description == store_content.DEMO_STORE_DESCRIPTION
        assert (
            stored.store_description_i18n
            == store_content.DEMO_STORE_DESCRIPTION_I18N
        )
        assert stored.store_description_i18n["en"] == (
            "Phone accessories, tested at our desk and delivered fast."
        )

    def test_a_second_run_changes_nothing(self, demo_tenant):
        store.seed_branding()
        assert store.seed_branding() == {"unchanged": 1}

    def test_skips_a_store_that_is_not_a_demo(self, demo_tenant):
        type(demo_tenant).objects.filter(pk=demo_tenant.pk).update(
            is_demo=False
        )

        assert store.seed_branding() == {"skipped_not_a_demo_tenant": 1}
        assert self._favicon_url(demo_tenant) == ""

    def test_skips_a_demo_without_a_primary_domain(self, demo_tenant):
        demo_tenant.domains.update(is_primary=False)

        assert store.seed_branding() == {"skipped_no_primary_domain": 1}


class TestPayWays:
    """The demo's cash-on-delivery fee is 2,00 EUR, and only that row."""

    @pytest.fixture(autouse=True)
    def _no_migration_seeded_pay_ways(self, db):
        """Migrations seed a cash-on-delivery row of their own."""

        PayWay.objects.all().delete()

    @staticmethod
    def _pay_way(key, cost, provider_code):

        pay_way = PayWay(cost=cost, provider_code=provider_code, key=key)
        pay_way.save()
        return pay_way

    def test_prices_only_the_cash_on_delivery_row(self, demo_tenant):
        cod = self._pay_way("PAY_ON_DELIVERY", 0, "cash_on_delivery")
        potg = self._pay_way("BOX_NOW_PAY_ON_THE_GO", 0, "boxnow_pay_on_the_go")
        card = self._pay_way("CREDIT_CARD", 0, "viva_wallet")

        assert store.seed_pay_ways() == {"updated": 1}

        for pay_way in (cod, potg, card):
            pay_way.refresh_from_db()
        assert cod.cost == store_content.DEMO_COD_COST
        assert potg.cost.amount == 0
        assert card.cost.amount == 0

    @pytest.mark.parametrize("amount", [0, "2.00"])
    def test_corrects_a_foreign_currency_even_at_the_right_amount(
        self, demo_tenant, amount
    ):

        cod = self._pay_way(
            "PAY_ON_DELIVERY", Money(amount, "USD"), "cash_on_delivery"
        )

        assert store.seed_pay_ways() == {"updated": 1}

        cod.refresh_from_db()
        assert cod.cost == store_content.DEMO_COD_COST
        assert str(cod.cost.currency) == "EUR"

    def test_a_second_run_changes_nothing(self, demo_tenant):
        self._pay_way("PAY_ON_DELIVERY", 0, "cash_on_delivery")
        store.seed_pay_ways()

        assert store.seed_pay_ways() == {"unchanged": 1}

    def test_skips_a_store_that_is_not_a_demo(self, demo_tenant):
        cod = self._pay_way("PAY_ON_DELIVERY", 0, "cash_on_delivery")
        type(demo_tenant).objects.filter(pk=demo_tenant.pk).update(
            is_demo=False
        )

        assert store.seed_pay_ways() == {"skipped_not_a_demo_tenant": 1}
        cod.refresh_from_db()
        assert cod.cost.amount == 0


class TestCachePurge(TestCase):
    """The purge must be scoped to the store that ran the seed.

    The storefront's Nitro cache is shared by every tenant on the
    deployment, and ``core.cache.nuxt`` scopes an eviction by reading
    ``connection.tenant.domains``. ``schema_context`` — which is what
    the command wraps the step loop in — installs a ``FakeTenant`` that
    has no domains, and the purge then silently widens to every store.
    """

    def _run(self, tenant):
        """Drive ``purge_caches`` with the tenant lookup stubbed out.

        Nothing here touches ``django.db.connection``: patching an
        attribute on the shared connection wrapper leaked into every
        later test in the run, which is a far worse bug than the one
        being pinned. The schema name it reads is whatever the test
        database reports, and the lookup that uses it is mocked anyway.
        """

        entered = []

        class _Ctx:
            def __enter__(inner):
                entered.append(tenant)
                return tenant

            def __exit__(inner, *exc):
                return False

        report = SimpleNamespace(total_django=3, total_nuxt=7, surfaces=[])
        with (
            mock.patch("tenant.models.Tenant.objects.filter") as tenant_filter,
            mock.patch.object(
                purge.tenant_utils, "tenant_context", return_value=_Ctx()
            ) as tenant_ctx,
            mock.patch(
                "core.cache.service.CacheService.purge_all",
                return_value=report,
            ) as purge_all,
        ):
            tenant_filter.return_value.first.return_value = tenant
            result = purge.purge_caches()
        return result, entered, tenant_ctx, purge_all

    def test_purges_inside_the_real_tenant_not_a_fake_one(self):
        tenant = SimpleNamespace(schema_name="demo")
        result, entered, tenant_ctx, purge_all = self._run(tenant)

        tenant_ctx.assert_called_once_with(tenant)
        self.assertEqual(entered, [tenant])
        purge_all.assert_called_once_with()
        self.assertEqual(result, {"django_keys": 3, "nuxt_keys": 7})

    def test_reports_rather_than_raises_when_the_tenant_row_is_gone(self):
        result, _entered, tenant_ctx, purge_all = self._run(None)

        self.assertEqual(result, {"skipped_no_tenant_row": 1})
        tenant_ctx.assert_not_called()
        purge_all.assert_not_called()


@pytest.mark.django_db
class TestLocales(TestCase):
    """The demo store has to SERVE the English it was given.

    Everything the seeder writes is bilingual, and none of it is
    reachable while `available_locales` is empty: empty means
    single-language, so the storefront 404s `/en` and hides it from the
    switcher, the hreflang set and the sitemap. Staging answered 404 on
    a store whose every string already had an English translation.
    """

    def test_skips_a_tenant_that_is_not_a_demo(self):

        # No demo tenant in this schema, so nothing to do — and nothing
        # that could start publishing a second locale on a real store.
        assert store.seed_locales() == {"skipped_not_a_demo_tenant": 1}

    def test_the_list_it_would_write_is_valid(self):
        """Whatever it writes must pass the field validator, which
        `save()` does not run — hence the `full_clean` in the step."""
        allowed = {code for code, _label in django_settings.LANGUAGES}
        locales = list(dict.fromkeys(["el", "en"]))
        assert set(locales) <= allowed, (locales, allowed)
        field = Tenant._meta.get_field("available_locales")
        assert isinstance(field, models.Field)
        field.run_validators(locales)

    def test_the_default_locale_is_never_duplicated(self):
        """A store whose default IS `en` would otherwise be given it
        twice, which the validator rejects."""

        field = Tenant._meta.get_field("available_locales")
        assert isinstance(field, models.Field)
        field.run_validators(list(dict.fromkeys(["en", "en"])))


class TestEnglishLegalDocuments(TestCase):
    """The documents that unblock the English locale.

    `Tenant` refuses a locale whose legal documents have no body in it,
    so these are what let the demo store serve `/en` at all.
    """

    def test_covers_every_slug_the_validator_checks(self):

        assert set(demo_legal.DOCUMENTS) == set(LEGAL_DOCUMENT_SLUGS)

    def test_section_ids_match_the_greek_document(self):
        """The legal route builds its table of contents from these ids.

        A translation that renames them gives the English page a TOC
        whose every anchor resolves to nothing — which is the bug the
        old compiled-in boilerplate shipped with on tenant #2.
        """

        def ids(html: str) -> list[str]:
            return re.findall(r'<section id="([a-z0-9-]+)"', html)

        for slug, document in demo_legal.DOCUMENTS.items():
            # The demo's own notice comes first, then the platform's
            # sections, in the Greek document's order.
            assert ids(document["body"]) == ids(
                demo_legal.DEMO_NOTICES[slug]
            ) + ids(LEGAL_DOCUMENTS[slug]["body"]), slug

    def test_substitutions_are_resolved(self):

        for slug in demo_legal.DOCUMENTS:
            rendered = demo_legal.render(
                slug, site_host="demo.example", store_name="Demo Store"
            )
            assert "{site_host}" not in rendered, slug
            assert "{store_name}" not in rendered, slug
            assert "demo.example" in rendered or "Demo Store" in rendered

    def test_each_document_says_it_is_a_demonstration(self):
        """A published legal page that reads as a real shop's is the one
        way this content could mislead somebody."""

        for slug in ("terms", "privacy"):
            body = demo_legal.DOCUMENTS[slug]["body"].lower()
            assert "demonstration" in body, slug
