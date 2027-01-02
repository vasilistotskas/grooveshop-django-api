from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import translation
from extra_settings.models import Setting

from order.payments import payment_hold
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user.factories import UserAccountFactory


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture(autouse=True)
def _windows(db):
    """The shipped defaults: 30 minutes' hold, 5 grace, 60 at most."""
    for name, value in (
        (payment_hold.HOLD_SETTING, 30),
        (payment_hold.GRACE_SETTING, 5),
        (payment_hold.MAX_HOLD_SETTING, 60),
        (payment_hold.FAILED_SETTING, 30),
        (payment_hold.ALERT_SETTING, 0),
    ):
        Setting.objects.update_or_create(
            name=name, defaults={"value_type": "int", "value_int": value}
        )


@pytest.fixture
def vouchers():
    """The orders whose voucher was asked for, by any path."""
    asked: list[int] = []
    with patch(
        "shipping.services.ShippingService.dispatch_create_shipment_task",
        side_effect=lambda order: asked.append(order.pk),
    ):
        yield asked


@pytest.fixture
def stripe_credentials():
    with patch(
        "order.payments.stripe_provider.tenant_credentials.stripe_credentials",
        return_value={
            "secret_key": "sk_test_dummy",
            "publishable_key": "pk_test_dummy",
            "live_mode": False,
        },
    ):
        yield


@pytest.fixture
def staff():
    return UserAccountFactory(admin=True)


@pytest.fixture
def client(staff):
    client = Client()
    client.force_login(staff, backend=PLATFORM_STAFF_BACKEND_PATH)
    return client
