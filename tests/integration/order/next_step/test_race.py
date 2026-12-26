"""Two act on one order at the same moment, on two real connections: a second
person ships it, or its voucher is canceled."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import translation

from order.admin import order_next_step
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from shipping_acs.enum import AcsShipmentState
from shipping_acs.factories import AcsShipmentFactory
from shipping_acs.models import AcsShipment
from shipping_acs.services.voucher_repairs import AcsVoucherRepairs
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.concurrency import Worker, in_thread
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

WAIT = 10


def _order(**tracking):
    return OrderFactory(
        **{
            "status": OrderStatus.PROCESSING,
            "payment_status": PaymentStatus.COMPLETED,
            "num_order_items": 0,
            "user": None,
            "tracking_number": "",
            "shipping_carrier": "",
            "metadata": {},
            **tracking,
        }
    )


def _opened(order):
    """The client, the address of the "Ship" dialog and what it showed."""
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    with translation.override("en"):
        url = reverse("admin:order_order_ship_order", args=[order.pk])
    shown = client.get(url).context["form"]["shown"].value()
    return client, url, {"_form_submitted": "on", "shown": shown}


def _stored(order):
    return Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk)


def test_the_second_waits_for_the_first_and_changes_nothing():
    order = _order()
    client, url, data = _opened(order)
    said: list[str] = []
    failures: list[BaseException] = []

    def second() -> None:
        with translation.override("en"):
            answer = client.post(
                url, {**data, "courier": "DHL", "tracking_number": "SECOND-2"}
            )
            said.extend(str(m) for m in get_messages(answer.wsgi_request))

    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        worker = in_thread(second, failures)
        assert worker.blocked_within(WAIT), failures
        add_tracking_info(locked, "FIRST-1", "ELTA")
    worker.finish(WAIT)

    assert failures == []
    assert said == [
        (
            f"Nothing was changed: order {order.pk} is not as it was when you "
            "opened it. It is now “Shipped” and its payment “Completed”."
        )
    ]
    assert _stored(order) == (OrderStatus.SHIPPED, "FIRST-1", "ELTA")
    assert [m for m in mail.outbox if "SECOND-2" in m.body] == []


def test_a_voucher_is_not_canceled_between_the_question_and_the_write():
    """The cancel waits for the order to ship as the dialog said, and is then
    the cancel of a shipped order's voucher; before the comparison, it would
    have been a changed order."""
    order = _order(tracking_number="9000000001", shipping_carrier="acs")
    shipment = AcsShipmentFactory(
        order=order,
        voucher_no="9000000001",
        shipment_state=AcsShipmentState.NEW,
    )
    client, url, data = _opened(order)
    failures: list[BaseException] = []
    canceling: list[Worker] = []
    waited: list[bool] = []
    judge = order_next_step.staff_steps

    def cancel() -> None:
        AcsVoucherRepairs.cancel_voucher(shipment, reason="replaced")

    def judge_as_the_cancel_arrives(candidate):
        canceling.append(in_thread(cancel, failures))
        waited.append(canceling[0].blocked_within(3))
        return judge(candidate)

    with (
        patch("shipping_acs.services.voucher_repairs.acs_client.AcsClient"),
        patch.object(
            order_next_step, "staff_steps", judge_as_the_cancel_arrives
        ),
    ):
        answer = client.post(url, data)
        canceling[0].finish(WAIT)

    assert (waited, failures) == ([True], [])
    assert [str(m) for m in get_messages(answer.wsgi_request)] == [
        f"Order {order.pk} marked as shipped"
    ]
    assert _stored(order) == (OrderStatus.SHIPPED, "9000000001", "acs")
    assert (
        AcsShipment.objects.get(pk=shipment.pk).shipment_state
        == AcsShipmentState.CANCELED
    )
