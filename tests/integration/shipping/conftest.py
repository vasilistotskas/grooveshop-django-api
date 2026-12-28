"""Fixtures of the shipping integration tests."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client
from django.utils import timezone
from djmoney.money import Money

from notification.models.notification import Notification
from order.models.order import Order
from order.signals import order_paid
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.factories import AcsPickupListFactory
from tests.integration.shipping.support import (
    AMOUNT,
    PAID,
    PENDING,
    UNPAID,
    B,
    Parcel,
)
from tests.utils.orders import carrier_terminal_pay_way, courier_cash_pay_way
from tests.utils.voucher_states import order_with_voucher


@pytest.fixture
def staff_client():
    """A platform superuser signed in to the admin."""
    user = get_user_model().objects.create_superuser(
        username="boss", email="boss@example.com", password="x"
    )
    client = Client()
    client.force_login(
        user, backend="tenant.auth_backends.PlatformStaffBackend"
    )
    return client


@pytest.fixture
def parcel_of(monkeypatch):
    """An order with a live voucher of a courier, past canceling, that follows
    *follows* (its number and courier; ``None``: its own)."""

    def make(
        code: str,
        status: str,
        *,
        cash: bool = True,
        follows: tuple[str, str] | None = B,
        payment: str | None = None,
    ) -> Parcel:
        order = order_with_voucher(
            code,
            "live",
            status=status,
            payment_status=payment or (PENDING if cash else PAID),
            shipping_price=AMOUNT,
        )
        if cash:
            order.pay_way = {
                "acs": courier_cash_pay_way,
                "boxnow": carrier_terminal_pay_way,
            }[code]()
            order.save(update_fields=["pay_way"])
        shipment = getattr(order, f"{code}_shipment")
        if code == "acs":
            shipment.pickup_list = AcsPickupListFactory()
            shipment.charge_type = (
                AcsChargeType.COD if cash else AcsChargeType.PREPAID
            )
            shipment.cod_amount = AMOUNT if cash else Money(0, "EUR")
        else:
            shipment.payment_mode = "cod" if cash else "prepaid"
            shipment.amount_to_be_collected = (
                AMOUNT if cash else Money(0, "EUR")
            )
        shipment.save()
        parcel = Parcel(code, order, monkeypatch)
        number, courier = follows or (parcel.number, code)
        Order.objects.filter(pk=order.pk).update(
            tracking_number=number,
            shipping_carrier=courier,
            closed_unpaid_at=timezone.now() if payment == UNPAID else None,
        )
        mail.outbox.clear()
        Notification.objects.all().delete()
        return parcel

    return make


@pytest.fixture
def staff_alerts(monkeypatch):
    """The alerts staff got of money that came after an order closed."""
    asked = MagicMock()
    monkeypatch.setattr(
        "order.tasks.email.PaymentReviewService.alert_payment_after_cancel",
        asked,
    )
    return lambda: [
        {"order_id": call.args[0], **call.kwargs}
        for call in asked.call_args_list
    ]


@pytest.fixture
def paid_orders():
    """The orders announced as paid."""
    announced = MagicMock()
    order_paid.connect(announced, weak=False)
    yield lambda: [call.kwargs["order"] for call in announced.call_args_list]
    order_paid.disconnect(announced)
