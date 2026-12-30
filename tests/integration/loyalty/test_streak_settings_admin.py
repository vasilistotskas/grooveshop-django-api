"""Saving the reading-streak settings through the store admin change page."""

from __future__ import annotations

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import translation
from extra_settings.models import Setting

from core.store_settings import store_setting
from tenant.settings_metadata import sync_setting_metadata
from tests.utils.admin_forms import submit_change_page
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

CHANGE = "admin:extra_settings_setting_change"
REFUSED_MESSAGE = (
    "This value cannot be used here. The text above says what the setting "
    "accepts."
)


@pytest.fixture(autouse=True)
def _english_and_synced_settings():
    Setting.set_defaults_from_settings()
    sync_setting_metadata()
    with translation.override("en"):
        yield


@pytest.fixture
def admin_client():
    client = Client(headers={"accept-language": "en"})
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    return client


@pytest.mark.parametrize(
    ("name", "lowest", "highest"),
    [
        ("LOYALTY_STREAK_DAYS", 1, settings.LOYALTY_STREAK_MAX_DAYS),
        (
            "LOYALTY_STREAK_GRACE_DAYS",
            0,
            settings.LOYALTY_STREAK_MAX_GRACE_DAYS,
        ),
    ],
)
def test_store_admin_saves_both_ends_of_the_streak_range(
    admin_client, name, lowest, highest
):
    row = Setting.objects.get(name=name)
    url = reverse(CHANGE, args=[row.pk])

    for value in (lowest, highest):
        response = submit_change_page(admin_client, url, value_int=str(value))

        assert response.status_code == 302
        row.refresh_from_db()
        assert row.value == value
        assert store_setting(name) == value


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("LOYALTY_STREAK_DAYS", 0),
        ("LOYALTY_STREAK_DAYS", settings.LOYALTY_STREAK_MAX_DAYS + 1),
        ("LOYALTY_STREAK_GRACE_DAYS", -1),
        (
            "LOYALTY_STREAK_GRACE_DAYS",
            settings.LOYALTY_STREAK_MAX_GRACE_DAYS + 1,
        ),
    ],
)
def test_store_admin_refuses_values_outside_the_streak_range(
    admin_client, name, refused
):
    row = Setting.objects.get(name=name)
    before = row.value

    response = submit_change_page(
        admin_client,
        reverse(CHANGE, args=[row.pk]),
        value_int=str(refused),
    )

    assert response.status_code == 200
    assert response.context["adminform"].form.errors == {
        "value_int": [REFUSED_MESSAGE]
    }
    row.refresh_from_db()
    assert row.value == before
    assert store_setting(name) == before
