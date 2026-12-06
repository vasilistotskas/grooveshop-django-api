"""Store-scoped locale resolution for builder reads (``builder.localization``)."""

from __future__ import annotations

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from builder.localization import requested_locale, resolve_locale
from tests.utils.staff import bind_store_tenant, unbind_store_tenant

pytestmark = pytest.mark.django_db


def _set_locales(tenant, *, default: str, available: list[str]) -> None:
    tenant.default_locale = default
    tenant.available_locales = available
    tenant.save(update_fields=["default_locale", "available_locales"])


def _request(query: dict[str, str] | None = None) -> Request:
    return Request(APIRequestFactory().get("/", query or {}))


class TestEnglishOnlyStore:
    @pytest.mark.parametrize("candidate", [None, "", "   ", "el", "de", " EN "])
    def test_resolve_locale_uses_store_default_and_served_locales(
        self, tenant, candidate
    ):
        _set_locales(tenant, default="en", available=["en"])

        assert resolve_locale(candidate) == "en"

    @pytest.mark.parametrize(
        "request_obj",
        [
            None,
            _request(),
            _request({"locale": ""}),
            _request({"locale": "   "}),
            _request({"locale": "el"}),
            _request({"locale": " EN "}),
        ],
        ids=["none", "missing", "blank", "spaces", "unserved-el", "padded-en"],
    )
    def test_requested_locale_falls_back_to_store_default(
        self, tenant, request_obj
    ):
        _set_locales(tenant, default="en", available=["en"])

        assert requested_locale(request_obj) == "en"


class TestBilingualGreekDefaultStore:
    @pytest.mark.parametrize(
        ("candidate", "expected"),
        [
            ("en", "en"),
            (" EN ", "en"),
            ("el", "el"),
            ("de", "el"),
            ("", "el"),
            (None, "el"),
        ],
    )
    def test_resolve_locale_accepts_served_and_falls_back_to_default(
        self, tenant, candidate, expected
    ):
        _set_locales(tenant, default="el", available=["el", "en"])

        assert resolve_locale(candidate) == expected

    def test_requested_locale_accepts_served_and_falls_back_to_default(
        self, tenant
    ):
        _set_locales(tenant, default="el", available=["el", "en"])

        assert requested_locale(_request({"locale": "en"})) == "en"
        assert requested_locale(_request({"locale": "de"})) == "el"
        assert requested_locale(None) == "el"


class TestNoBoundTenant:
    def test_resolve_locale_refuses_when_no_store_is_bound(self):
        previous = bind_store_tenant(None)
        try:
            with pytest.raises(RuntimeError, match="bound store"):
                resolve_locale("en")
        finally:
            unbind_store_tenant(previous)

    def test_requested_locale_refuses_when_no_store_is_bound(self):
        previous = bind_store_tenant(None)
        try:
            with pytest.raises(RuntimeError, match="bound store"):
                requested_locale(None)
        finally:
            unbind_store_tenant(previous)
