"""The agent gateway's brand guide read (``/api/v1/agent/internal/brand-guide``)."""

from __future__ import annotations

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from builder.models import BrandGuide, FormOfAddress
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

SECRET = "gateway-secret"


@pytest.fixture
def tenant():
    store = store_tenant(
        "chat_brand_guide_store", available_locales=["el", "en"]
    )
    previous = bind_store_tenant(store)
    yield store
    unbind_store_tenant(previous)


def _read(token: str | None = SECRET):
    headers = {} if token is None else {"X-Internal-Token": token}
    return APIClient().get(
        reverse("agent-internal-brand-guide"),
        headers=headers,
    )


def _create_guide(
    *,
    form_of_address: str = FormOfAddress.INFORMAL,
    never_translate: list[str] | None = None,
    languages: dict | None = None,
    revision: int = 2,
) -> BrandGuide:
    return BrandGuide.objects.create(
        form_of_address=form_of_address,
        never_translate=(
            ["GrooveShop", "KefirPro"]
            if never_translate is None
            else never_translate
        ),
        languages=(
            {
                "el": {
                    "about": "Ελληνικό κατάστημα.",
                    "tone": "Φιλικό και άμεσο.",
                    "avoid": "Μην αναφέρετε εσωτερικούς προμηθευτές.",
                    "examples": ["Γεια σου!", "Πώς μπορώ να βοηθήσω;"],
                },
                "en": {
                    "about": "Greek online shop.",
                    "tone": "Friendly and direct.",
                    "avoid": "Never mention internal suppliers.",
                    "examples": ["Hi there!"],
                },
            }
            if languages is None
            else languages
        ),
        revision=revision,
        updated_by_staff_id=42,
    )


@pytest.mark.parametrize("token", [None, "", "wrong", "caf\xe9"])
def test_hides_itself_without_the_secret(tenant, settings, token):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    _create_guide()

    response = _read(token)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "enabled" not in response.json()


def test_an_unset_secret_opens_nothing(tenant, settings):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = ""
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    _create_guide()

    response = _read("")

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_returns_disabled_with_nothing_of_guide_when_setting_is_off(
    tenant, settings
):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    _create_guide()

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"enabled": False}


def test_returns_disabled_with_nothing_of_guide_when_no_guide_saved(
    tenant, settings
):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"enabled": False}


def test_returns_guide_without_avoid_or_staff_metadata_when_enabled(
    tenant, settings
):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    tenant.default_locale = "el"
    tenant.available_locales = ["el", "en"]
    tenant.save(update_fields=["default_locale", "available_locales"])
    _create_guide(revision=3)

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "enabled": True,
        "revision": 3,
        "formOfAddress": "informal",
        "neverTranslate": ["GrooveShop", "KefirPro"],
        "languages": {
            "el": {
                "about": "Ελληνικό κατάστημα.",
                "tone": "Φιλικό και άμεσο.",
                "examples": ["Γεια σου!", "Πώς μπορώ να βοηθήσω;"],
            },
            "en": {
                "about": "Greek online shop.",
                "tone": "Friendly and direct.",
                "examples": ["Hi there!"],
            },
        },
    }


def test_omits_languages_the_store_does_not_serve(tenant, settings):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    tenant.default_locale = "el"
    tenant.available_locales = ["el"]
    tenant.save(update_fields=["default_locale", "available_locales"])
    _create_guide(revision=5)

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "enabled": True,
        "revision": 5,
        "formOfAddress": "informal",
        "neverTranslate": ["GrooveShop", "KefirPro"],
        "languages": {
            "el": {
                "about": "Ελληνικό κατάστημα.",
                "tone": "Φιλικό και άμεσο.",
                "examples": ["Γεια σου!", "Πώς μπορώ να βοηθήσω;"],
            },
        },
    }


def test_skips_served_language_missing_from_guide(tenant, settings):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    tenant.default_locale = "el"
    tenant.available_locales = ["el", "en"]
    tenant.save(update_fields=["default_locale", "available_locales"])
    _create_guide(
        revision=6,
        languages={
            "el": {
                "about": "Ελληνικό κατάστημα.",
                "tone": "Φιλικό και άμεσο.",
                "avoid": "Μην αναφέρετε εσωτερικούς προμηθευτές.",
                "examples": ["Γεια σου!"],
            },
        },
    )

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "enabled": True,
        "revision": 6,
        "formOfAddress": "informal",
        "neverTranslate": ["GrooveShop", "KefirPro"],
        "languages": {
            "el": {
                "about": "Ελληνικό κατάστημα.",
                "tone": "Φιλικό και άμεσο.",
                "examples": ["Γεια σου!"],
            },
        },
    }


def test_preserves_entry_with_empty_texts(tenant, settings):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    tenant.default_locale = "el"
    tenant.available_locales = ["el"]
    tenant.save(update_fields=["default_locale", "available_locales"])
    _create_guide(
        revision=7,
        never_translate=[],
        languages={
            "el": {
                "about": "",
                "tone": "",
                "avoid": "",
                "examples": [],
            },
        },
    )

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "enabled": True,
        "revision": 7,
        "formOfAddress": "informal",
        "neverTranslate": [],
        "languages": {
            "el": {
                "about": "",
                "tone": "",
                "examples": [],
            },
        },
    }


def test_emits_languages_in_served_locales_order(tenant, settings):
    settings.AGENT_GATEWAY_INTERNAL_SECRET = SECRET
    switch_store_settings(CHAT_BRAND_GUIDE_ENABLED=True)
    tenant.default_locale = "en"
    tenant.available_locales = ["en", "el"]
    tenant.save(update_fields=["default_locale", "available_locales"])
    _create_guide(revision=8)

    response = _read()

    assert response.status_code == status.HTTP_200_OK
    assert list(response.json()["languages"]) == ["en", "el"]
