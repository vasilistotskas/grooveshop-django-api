"""``TenantConfig.preferences.checkoutReminders``: the checkout offers a guest
a reminder only where the store sends one (django#1082).

The answer is the sender's own rule
(``cart.checkout_reminder.reminders_are_sent``), and whatever changes it
reaches the next resolve.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import Client

from cart.checkout_reminder import REMINDER_EMAIL
from core.tasks import purge_store_pages_task
from emails.models import EmailSwitch
from tenant.features import CHECKOUT_REMINDERS, effective_preferences
from tenant.models import Tenant, TenantDomain
from tests.utils.checkout_reminders import set_reminder_hours
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

DOMAIN = "reminding-store.example"


@pytest.fixture(autouse=True)
def _cart_on(db):
    switch_store_settings(CART_ENABLED=True, CATALOGUE_ENABLED=True)


@pytest.fixture
def store(bind_tenant_and_schema) -> Tenant:
    """A store whose writes are in its own schema, as its admin's are."""
    tenant = store_tenant("reminding_store")
    TenantDomain.objects.create(tenant=tenant, domain=DOMAIN, is_primary=True)
    bind_tenant_and_schema(tenant)
    return tenant


def _on() -> bool:
    return effective_preferences(Tenant(schema_name="acme", name="Acme"))[
        CHECKOUT_REMINDERS
    ]


def _resolved() -> bool:
    response = Client().get(f"/api/v1/tenant/resolve?domain={DOMAIN}")
    assert response.status_code == 200
    return response.json()["preferences"]["checkoutReminders"]


def test_a_store_with_no_step_reminds_nobody():
    set_reminder_hours()

    assert _on() is False


def test_a_store_with_a_step_reminds():
    set_reminder_hours(1)

    assert _on() is True


def test_a_store_that_switched_the_email_off_does_not():
    set_reminder_hours(1)
    EmailSwitch.objects.create(type_key=REMINDER_EMAIL)

    assert _on() is False


def test_another_email_switched_off_changes_nothing():
    set_reminder_hours(1)
    EmailSwitch.objects.create(type_key="order.review_request")

    assert _on() is True


@pytest.mark.parametrize("switch", ["CART_ENABLED", "CATALOGUE_ENABLED"])
def test_a_store_without_a_cart_does_not(switch):
    set_reminder_hours(1)
    switch_store_settings(**{switch: False})

    assert _on() is False


class TestAChangeReachesTheNextResolve:
    def test_the_hours(self, store):
        set_reminder_hours()
        assert _resolved() is False

        set_reminder_hours(1, 24)
        assert _resolved() is True

        set_reminder_hours()
        assert _resolved() is False

    def test_the_emails_switch(self, store):
        set_reminder_hours(1)
        assert _resolved() is True

        row = EmailSwitch.objects.create(type_key=REMINDER_EMAIL)
        assert _resolved() is False

        row.delete()
        assert _resolved() is True

    def test_the_cart(self, store):
        set_reminder_hours(1)
        assert _resolved() is True

        switch_store_settings(CART_ENABLED=False)
        assert _resolved() is False


class TestTheStorefrontsCopy:
    """The storefront keeps the payload for minutes. A saved setting drops
    that copy through the ``settings`` surface; the email's switch is a row
    of its own, so it asks for the purge itself."""

    def test_the_reminders_switch_purges_it_both_ways(self, store):
        with patch.object(purge_store_pages_task, "apply_async") as queued:
            row = EmailSwitch.objects.create(type_key=REMINDER_EMAIL)
            row.delete()

        assert [
            made.kwargs["headers"]["_schema_name"]
            for made in queued.call_args_list
        ] == [store.schema_name] * 2

    def test_another_emails_switch_does_not(self, store):
        with patch.object(purge_store_pages_task, "apply_async") as queued:
            EmailSwitch.objects.create(type_key="order.review_request")

        queued.assert_not_called()
