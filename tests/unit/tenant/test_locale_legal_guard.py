"""Enabling a locale is refused while its legal documents are missing.

``Tenant.clean`` guards the TRANSITION, not the state: only locales this
save adds are checked. A tenant whose stored set is already inconsistent
— ``en`` served with Greek-only legal documents — must stay
editable for every unrelated field, or the guard would lock operators
out of rows it was meant to protect.

The coverage rule itself is tested in
``tests/unit/page_config/test_legal_translation_coverage.py``; what is
asserted here is the wiring: which locales get checked, and when the
check is skipped.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.core.exceptions import ValidationError
from django.utils import translation

from page_config.legal_documents import LEGAL_DOCUMENT_SLUGS
from tenant.models import Tenant
from tenant.models.tenant_rules import (
    newly_added_locales,
    validate_legal_documents_for_new_locales,
)
from tests.utils.staff import store_tenant

GREEK_ONLY = {slug: {"el"} for slug in LEGAL_DOCUMENT_SLUGS}
BOTH = {slug: {"el", "en"} for slug in LEGAL_DOCUMENT_SLUGS}


@pytest.fixture
def tenant(db) -> Tenant:
    return store_tenant(
        "guardtest", default_locale="el", available_locales=["el"]
    )


def _run_clean(tenant: Tenant, coverage: dict[str, set[str]]) -> None:
    with (
        mock.patch("django_tenants.utils.schema_exists", return_value=True),
        mock.patch("django_tenants.utils.tenant_context"),
        mock.patch(
            "page_config.content_pages.legal_translation_coverage",
            return_value=coverage,
        ),
    ):
        validate_legal_documents_for_new_locales(tenant)


class TestNewlyAddedLocales:
    def test_reports_only_what_this_save_adds(self, tenant: Tenant) -> None:
        tenant.available_locales = ["el", "en"]

        assert newly_added_locales(tenant) == ["en"]

    def test_an_unchanged_set_adds_nothing(self, tenant: Tenant) -> None:
        assert newly_added_locales(tenant) == []

    def test_removing_a_locale_adds_nothing(self, tenant: Tenant) -> None:
        tenant.available_locales = []

        assert newly_added_locales(tenant) == []

    def test_an_unsaved_tenant_has_no_previous_set(self) -> None:
        # Provisioning seeds the documents AFTER the row exists, so
        # there is nothing to validate against yet.
        fresh = Tenant(schema_name="fresh", name="Fresh", default_locale="el")
        fresh.available_locales = ["el", "en"]

        assert newly_added_locales(fresh) == []


class TestLegalDocumentGuard:
    def test_refuses_a_locale_with_no_translated_documents(
        self, tenant: Tenant
    ) -> None:
        tenant.available_locales = ["el", "en"]

        with pytest.raises(ValidationError) as excinfo:
            _run_clean(tenant, GREEK_ONLY)

        message = str(excinfo.value)
        assert "available_locales" in excinfo.value.message_dict
        for slug in LEGAL_DOCUMENT_SLUGS:
            assert slug in message
        assert "en" in message

    def test_allows_a_locale_whose_documents_are_translated(
        self, tenant: Tenant
    ) -> None:
        tenant.available_locales = ["el", "en"]

        _run_clean(tenant, BOTH)

    def test_names_only_the_untranslated_document(self, tenant: Tenant) -> None:
        coverage = {**BOTH, "privacy": {"el"}}
        tenant.available_locales = ["el", "en"]

        with pytest.raises(ValidationError) as excinfo:
            _run_clean(tenant, coverage)

        assert "privacy" in str(excinfo.value)
        assert "terms" not in str(excinfo.value)

    def test_a_missing_cookie_policy_is_not_said_to_refuse_orders(
        self, tenant: Tenant
    ) -> None:
        """Checkout refuses orders only without the terms of use or the
        privacy policy (``CHECKOUT_CONSENT_SLUGS``); the message says so
        rather than blame the cookie policy for it."""
        coverage = {**BOTH, "cookies": {"el"}}
        tenant.available_locales = ["el", "en"]

        with (
            translation.override("en"),
            pytest.raises(ValidationError) as excinfo,
        ):
            _run_clean(tenant, coverage)

        assert excinfo.value.message_dict == {
            "available_locales": [
                (
                    "Translate these legal documents before serving the "
                    "locale: the storefront shows them in another language "
                    "and, while the terms of use or the privacy policy have "
                    "no text in it, checkout refuses every order there: "
                    "cookies (en)"
                )
            ]
        }

    def test_leaves_an_already_inconsistent_tenant_editable(
        self, tenant: Tenant
    ) -> None:
        # An already inconsistent state: `en` already stored, documents Greek-only.
        # Saving an unrelated field must not be blocked by history.
        tenant.available_locales = ["el", "en"]
        tenant.save()
        tenant.name = "Renamed"

        _run_clean(tenant, GREEK_ONLY)

    def test_skips_when_the_schema_does_not_exist_yet(
        self, tenant: Tenant
    ) -> None:
        tenant.available_locales = ["el", "en"]

        with (
            mock.patch(
                "django_tenants.utils.schema_exists", return_value=False
            ),
            mock.patch(
                "page_config.content_pages.legal_translation_coverage"
            ) as reader,
        ):
            validate_legal_documents_for_new_locales(tenant)

        reader.assert_not_called()

    def test_clean_runs_the_guard(self, tenant: Tenant) -> None:
        # Without this, deleting the call from `clean()` breaks nothing:
        # every other test here drives the private method directly, and
        # the admin only ever goes through `clean()`.
        tenant.available_locales = ["el", "en"]

        with (
            mock.patch("django_tenants.utils.schema_exists", return_value=True),
            mock.patch("django_tenants.utils.tenant_context"),
            mock.patch(
                "page_config.content_pages.legal_translation_coverage",
                return_value=GREEK_ONLY,
            ),
            pytest.raises(ValidationError) as excinfo,
        ):
            tenant.clean()

        assert "available_locales" in excinfo.value.message_dict

    def test_does_not_read_the_schema_when_nothing_was_added(
        self, tenant: Tenant
    ) -> None:
        with mock.patch(
            "page_config.content_pages.legal_translation_coverage"
        ) as reader:
            validate_legal_documents_for_new_locales(tenant)

        reader.assert_not_called()
