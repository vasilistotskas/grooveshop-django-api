"""When the shipping email is due, and which task has it to send.

What every order email shares (sent once, given back) is in
``test_email_claim.py``.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.db import connection

from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.tasks import shipping_email
from order.tasks.shipping_email import (
    SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG,
    send_shipping_notification_email,
    shipped_email_waits,
    shipping_email_settled,
)
from shipping_acs.factories import AcsShipmentFactory
from tests.utils.celery import retry_signature

pytestmark = pytest.mark.django_db


def _shipped_order() -> Order:
    """A SHIPPED order with tracking, and no email marked.

    Written with ``queryset.update`` rather than ``save``: saving the
    status transition fires ``order_status_changed``, which under
    ``CELERY_TASK_ALWAYS_EAGER`` runs this very task.
    """
    order = OrderFactory(num_order_items=0)
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.SHIPPED,
        tracking_number="TRK-123456",
        shipping_carrier="ACS",
        metadata={},
    )
    order.refresh_from_db()
    # The mails of its creation.
    mail.outbox.clear()
    return order


def _metadata(order: Order) -> dict:
    return Order.objects.values_list("metadata", flat=True).get(pk=order.pk)


def _first_try_fails(order: Order) -> Retry:
    with (
        patch(
            "emails.transport.EmailMultiAlternatives.send",
            side_effect=OSError("relay down"),
        ),
        pytest.raises(Retry) as caught,
    ):
        send_shipping_notification_email.apply(args=[order.pk], throw=True)
    assert SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG in _metadata(order)
    return caught.value


def _voucher_is_canceled(order: Order) -> None:
    AcsShipmentFactory(
        order=order, voucher_no="TRK-123456", shipment_state="canceled"
    )


class TestARetryThatFindsItNotDue:
    def test_the_number_after_a_canceled_voucher_is_emailed_once(self):
        """The first send fails, the voucher is canceled before the retry,
        and staff write the number of the parcel they send instead."""
        order = _shipped_order()
        retry = _first_try_fails(order)
        _voucher_is_canceled(order)

        assert retry_signature(retry).apply(throw=True).result is True
        assert mail.outbox == []
        assert _metadata(order) == {}

        Order.objects.get(pk=order.pk).add_tracking_info("NEW-2", "ELTA")

        assert ["NEW-2" in m.body for m in mail.outbox] == [True]
        assert _metadata(order)[SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG] is True

    def test_a_number_written_before_the_retry_is_the_retrys_to_send(self):
        """Its own task finds that another has the email and stands down."""
        order = _shipped_order()
        retry = _first_try_fails(order)
        _voucher_is_canceled(order)
        Order.objects.get(pk=order.pk).add_tracking_info("NEW-2", "ELTA")
        assert mail.outbox == []

        assert retry_signature(retry).apply(throw=True).result is True

        assert ["NEW-2" in m.body for m in mail.outbox] == [True]
        assert _metadata(order)[SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG] is True

    def test_a_parcel_that_arrived_gives_it_back(self):
        order = _shipped_order()
        retry = _first_try_fails(order)
        Order.objects.filter(pk=order.pk).update(status=OrderStatus.DELIVERED)

        assert retry_signature(retry).apply(throw=True).result is True

        assert mail.outbox == []
        assert _metadata(order) == {}


@pytest.mark.django_db(transaction=True)
def test_a_number_written_as_the_retry_judges_is_emailed_by_its_own_task():
    """The writer waits for the order's lock. By then the retry has given the
    email back, so the number's own task finds it nobody's."""
    order = _shipped_order()
    retry = _first_try_fails(order)
    _voucher_is_canceled(order)
    judge = shipping_email.has_tracking_to_send
    order_seen: list[bool] = []
    wrote = threading.Event()

    def write() -> None:
        connection.close()
        try:
            Order.objects.get(pk=order.pk).add_tracking_info("NEW-2", "ELTA")
        finally:
            wrote.set()
            connection.close()

    writer = threading.Thread(target=write)

    def judge_as_a_number_is_written(candidate: Order) -> bool:
        due = judge(candidate)
        if not order_seen:
            writer.start()
            order_seen.append(wrote.wait(timeout=1.5))
        return due

    with patch.object(
        shipping_email, "has_tracking_to_send", judge_as_a_number_is_written
    ):
        assert retry_signature(retry).apply(throw=True).result is True
        writer.join()

    assert order_seen == [False]  # blocked while the retry judged
    assert ["NEW-2" in m.body for m in mail.outbox] == [True]
    assert _metadata(order)[SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG] is True


class TestWhatStaffAreTold:
    """Told that the email went out only once it did: a task that has it may
    still give it back."""

    @pytest.mark.parametrize(
        ("mark", "settled"),
        [(None, False), ("a-task-id", False), (True, True)],
        ids=["nobody", "a task has it", "sent"],
    )
    def test_an_order_without_a_number(self, mark, settled):
        order = _shipped_order()
        order.tracking_number = ""
        order.metadata = {SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG: mark}

        assert shipping_email_settled(order) is settled
        assert shipped_email_waits(order) is not settled
