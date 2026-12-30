"""A change to a fact a legal page states purges the store's pages.

The legal pages are cached with the page surface, and their generated
blocks (``page_config.legal_disclosures``) state the store's setup: a
change to that setup that did not purge them would serve the old seller,
cookie table or recipients until something else did.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from extra_settings.models import Setting

from page_config.cache_surfaces import SURFACES
from page_config.models import ContentPage
from page_config.tasks import purge_legal_disclosures
from tests.utils.checkout_reminders import set_reminder_hours
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

DISPATCH = "tenant.switches.dispatch_on_commit"
STALE = "page_config.signals.mark_model_stale"


def _write(name: str, value: str) -> None:
    Setting.objects.update_or_create(
        name=name,
        defaults={"value_type": Setting.TYPE_STRING, "value_string": value},
    )


@pytest.fixture
def in_a_store(bind_tenant_and_schema):
    """The connection on a store's schema, where its settings live."""
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))


@pytest.mark.usefixtures("in_a_store")
@pytest.mark.parametrize(
    "name",
    [
        "INVOICE_SELLER_NAME",
        "DATA_PROTECTION_OFFICER_CONTACT",
        "OLD_GUEST_CART_CLEANUP_DAYS",
        "EMAIL_LOG_RETENTION_DAYS",
        "FORM_ANSWERS_RETENTION_DAYS",
        "CART_ENABLED",
        "CATALOGUE_ENABLED",
        "WEB_PUSH_ENABLED",
        "CUSTOMER_ACCOUNTS_ENABLED",
        "LOYALTY_ENABLED",
        "LOYALTY_STREAK_POINTS",
    ],
)
def test_a_setting_the_pages_state_purges_them(name):
    with patch(STALE) as stale:
        _write(name, "Acme")

    assert stale.call_args_list == [call(ContentPage)]


@pytest.mark.usefixtures("in_a_store")
def test_the_checkout_reminder_hours_purge_them():
    with patch(STALE) as stale:
        set_reminder_hours(1, 24)

    assert stale.call_args_list == [call(ContentPage)]


def test_the_agent_commerce_switch_purges_them():
    """The switch the gateway's shopping chat answers on decides whether
    the store's AI provider is a recipient. Its save also moves the
    store's resolve cache, which reads the store's row."""
    previous = bind_store_tenant(store_tenant("shop_one"))
    try:
        with patch(STALE) as stale:
            switch_store_settings(AGENT_COMMERCE_ENABLED=False)
    finally:
        unbind_store_tenant(previous)

    assert stale.call_args_list == [call(ContentPage)]


@pytest.mark.usefixtures("in_a_store")
def test_another_setting_purges_nothing():
    with patch(STALE) as stale:
        _write("RETURN_FEES", "free")

    stale.assert_not_called()


def test_the_platforms_own_row_purges_nothing():
    """A row in the public schema is the platform's: a purge from there
    would reach every store (``tests_mt`` runs the whole chain)."""
    with patch(STALE) as stale:
        _write("INVOICE_SELLER_NAME", "Platform")

    stale.assert_not_called()


def test_a_service_switched_on_purges_the_store_it_moved_on():
    tenant = store_tenant("shop_pixel")

    with patch(DISPATCH) as dispatch:
        tenant.tiktok_pixel_id = "C4ABCDEFGHIJ"
        tenant.save()

    assert [
        c
        for c in dispatch.call_args_list
        if c.args[0] is purge_legal_disclosures
    ] == [call(purge_legal_disclosures, schema_name="shop_pixel")]


def test_a_tenant_save_that_leaves_the_services_alone_purges_nothing():
    tenant = store_tenant("shop_rename")

    with patch(DISPATCH) as dispatch:
        tenant.name = "Renamed"
        tenant.save()

    assert [
        c
        for c in dispatch.call_args_list
        if c.args[0] is purge_legal_disclosures
    ] == []


def test_the_page_surface_follows_the_records_the_pages_state():
    (surface,) = [
        surface
        for surface in SURFACES
        if "page_config.ContentPage" in surface.invalidated_by
    ]

    assert {
        "emails.EmailSwitch",
        "pay_way.PayWay",
        "shipping.ShippingProvider",
        "videos.EmbeddedVideo",
    } <= set(surface.invalidated_by)
