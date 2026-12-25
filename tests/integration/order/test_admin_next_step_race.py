"""Two people ship one order at the same moment, on two real connections."""

from __future__ import annotations

import threading

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import translation

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.lifecycle.tracking import add_tracking_info
from order.models.order import Order
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

WAIT = 10


def test_the_second_waits_for_the_first_and_changes_nothing():
    order = OrderFactory(
        status=OrderStatus.PROCESSING,
        payment_status=PaymentStatus.COMPLETED,
        num_order_items=0,
        user=None,
        tracking_number="",
        shipping_carrier="",
        metadata={},
    )
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    with translation.override("en"):
        url = reverse("admin:order_order_ship_order", args=[order.pk])
    shown = client.get(url).context["form"]["shown"].value()
    said: list[str] = []

    def second() -> None:
        try:
            with translation.override("en"):
                answer = client.post(
                    url,
                    {
                        "_form_submitted": "on",
                        "shown": shown,
                        "courier": "DHL",
                        "tracking_number": "SECOND-2",
                    },
                )
                said.extend(str(m) for m in get_messages(answer.wsgi_request))
        finally:
            connection.close()

    thread = threading.Thread(target=second)
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        thread.start()
        thread.join(1.5)
        assert thread.is_alive(), "the second did not wait for the first"
        add_tracking_info(locked, "FIRST-1", "ELTA")
    thread.join(WAIT)
    assert not thread.is_alive()

    assert said == [
        (
            f"Nothing was changed: order {order.pk} is not as it was when you "
            "opened it. It is now “Shipped” and its payment “Completed”."
        )
    ]
    assert Order.objects.values_list(
        "status", "tracking_number", "shipping_carrier"
    ).get(pk=order.pk) == (OrderStatus.SHIPPED, "FIRST-1", "ELTA")
    assert [m for m in mail.outbox if "SECOND-2" in m.body] == []
