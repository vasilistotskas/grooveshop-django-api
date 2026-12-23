"""Fixtures of the checkout reminder's tests."""

from __future__ import annotations

import pytest

from cart.reminder_switch import REMINDER_EMAIL
from emails.services import set_switch
from tests.utils.staff import (
    bind_store_tenant,
    store_staff,
    store_tenant,
    unbind_store_tenant,
)


@pytest.fixture
def store():
    """A store of its own: this suite's schema is ``public``, where an
    opt-out is the platform's and touches no cart."""
    tenant = store_tenant("reminder_store", default_locale="en")
    previous = bind_store_tenant(tenant)
    yield tenant
    unbind_store_tenant(previous)


@pytest.fixture
def switch_reminders_off(store):
    """Turn the reminder off on the store's emails page: the switches are
    cached per the store row's generation."""
    staff = store_staff(store, is_superuser=True)

    def switch_off() -> None:
        set_switch(staff, REMINDER_EMAIL, enabled=False)
        # The next request or task reads the store anew.
        store.refresh_from_db()

    return switch_off
