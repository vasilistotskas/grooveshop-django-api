"""What becomes of an email staff asked for when something changed before its
task ran, and what a send that did not go out leaves behind."""

from __future__ import annotations

from datetime import timedelta
from html import unescape
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.cache import cache
from django.urls import reverse
from django.utils import formats, timezone, translation

from emails.models import EmailSwitch
from order.communications.email_claim import ADDRESS_CHANGED, SENT
from order.enum.status import OrderStatus
from order.models import Order
from order.privacy import erase_orders
from order.tasks.shipping_email import (
    shipped_email_waits,
    shipping_email_settled,
)
from tests.integration.order.email_again.support import (
    ADDRESS,
    CARD,
    CONFIRMED,
    CORRECTED,
    OTHER,
    TRANSPORT,
    a_credit,
    a_receipt,
    a_refund,
    a_shipped_order,
    an_order,
    lines,
    offered_by,
    press,
    press_with_no_worker,
    quiet,
    sent_to,
)
from tests.utils.mail import multipart_email

pytestmark = pytest.mark.django_db

EVERY_EMAIL = [
    "order.received",
    "order.shipped",
    "order.receipt_issued",
    "order.credit_issued",
    "order.refunded",
    "order.delivered",
]


def _order_of(type_key):
    if type_key == "order.delivered":
        return an_order(OrderStatus.DELIVERED)
    order = a_shipped_order()
    a_receipt(order)
    a_credit(order)
    a_refund(order)
    return order


def _turn(type_key, *, on):
    """The store's switch. Its cached value is per cache generation, which a
    write moves in a bound store and not here."""
    if on:
        EmailSwitch.objects.filter(type_key=type_key).delete()
    else:
        EmailSwitch.objects.create(type_key=type_key)
    cache.clear()


def _due(order, type_key):
    [due] = [each for each in offered_by(order) if each.type_key == type_key]
    return due


@pytest.mark.parametrize("type_key", EVERY_EMAIL)
class TestTheAddressStaffSaw:
    def test_another_one_gets_nothing_until_staff_ask_for_it(self, type_key):
        order = _order_of(type_key)
        run = press_with_no_worker(order, type_key)
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        run()

        assert sent_to() == []
        assert [(line.get("status"), line["to"]) for line in lines(order)] == [
            (None, ADDRESS),
            (ADDRESS_CHANGED, CORRECTED),
        ]

        press(order, type_key)
        assert sent_to() == [CORRECTED]

    def test_a_retry_too(self, type_key):
        order = _order_of(type_key)
        run = press_with_no_worker(order, type_key)
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        run(retries=2)

        assert sent_to() == []

    def test_the_message_names_no_address(self, type_key):
        order = _order_of(type_key)
        run = press_with_no_worker(order, type_key)

        assert ADDRESS not in repr(run.keywords)

    def test_an_erased_customer_gets_nothing(self, type_key):
        order = _order_of(type_key)
        run = press_with_no_worker(order, type_key)
        erase_orders([order.pk], placeholder_email="deleted@deleted.invalid")

        run()

        assert sent_to() == []
        assert [(line.get("status"), line["to"]) for line in lines(order)] == [
            (None, "[deleted]"),
            ("not_due", "[deleted]"),
        ]


@pytest.mark.parametrize("type_key", EVERY_EMAIL)
class TestAnEmailThatHadGoneBefore:
    """A later send that does not go out leaves it sent: no event sends it a
    second time by itself."""

    def _is_still_sent(self, order, type_key):
        due = _due(order, type_key)
        assert due.state is SENT
        due.task.apply(args=due.args, task_id=OTHER)
        assert sent_to() == [ADDRESS]

    def test_a_failed_one(self, type_key):
        order = _order_of(type_key)
        press(order, type_key)
        run = press_with_no_worker(order, type_key)

        with patch(TRANSPORT, side_effect=OSError("relay down")):
            run(retries=3)

        assert lines(order)[-1]["status"] == "failed"
        self._is_still_sent(order, type_key)

    def test_one_whose_address_changed(self, type_key):
        order = _order_of(type_key)
        press(order, type_key)
        run = press_with_no_worker(order, type_key)
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        run()

        self._is_still_sent(order, type_key)

    def test_one_that_took_over_from_a_task_that_was_gone(self, type_key):
        order = _order_of(type_key)
        press(order, type_key)
        press_with_no_worker(order, type_key)
        later = timezone.now() + timedelta(hours=1)
        with patch(
            "order.communications.email_claim.timezone.now", return_value=later
        ):
            run = press_with_no_worker(order, type_key)

        with patch(TRANSPORT, side_effect=OSError("relay down")):
            run(retries=3)

        self._is_still_sent(order, type_key)


def test_the_order_is_known_to_be_told_while_and_after_it_is_asked_again():
    """What the page and the "Ship" dialog say of the shipping email."""
    order = a_shipped_order()
    press(order, "order.shipped")
    run = press_with_no_worker(order, "order.shipped")
    Order.objects.filter(pk=order.pk).update(tracking_number="")

    def told():
        now = Order.objects.get(pk=order.pk)
        return shipping_email_settled(now), shipped_email_waits(now)

    assert told() == (True, False)
    run()
    assert lines(order)[-1]["status"] == "not_due"
    assert told() == (True, False)


def test_an_email_the_store_turned_off_meanwhile_says_so():
    order = an_order(OrderStatus.DELIVERED)
    run = press_with_no_worker(order, "order.delivered")
    _turn("order.delivered", on=False)

    run()

    assert sent_to() == []
    assert [line.get("status") for line in lines(order)] == [
        None,
        "skipped_switched_off",
    ]
    _turn("order.delivered", on=True)
    due = _due(order, "order.delivered")
    assert (due.state, due.last.status) == (SENT, "skipped_switched_off")


def test_an_events_email_the_store_turned_off_leaves_no_line():
    order = an_order(OrderStatus.DELIVERED)
    due = _due(order, "order.delivered")
    _turn("order.delivered", on=False)

    due.task.apply(args=due.args, task_id=OTHER)

    assert lines(order) == []


class TestWhatTheEmailSays:
    @pytest.mark.parametrize(
        ("language", "said", "processing"),
        [
            ("en", "Your payment has been received.", "now being processed"),
            ("el", "Η πληρωμή σας έχει ληφθεί.", "υπό επεξεργασία"),
        ],
    )
    def test_a_completed_order_is_not_being_processed(
        self, language, said, processing
    ):
        order = an_order(
            OrderStatus.COMPLETED, settlement=CARD, language_code=language
        )
        due = _due(order, CONFIRMED)
        due.task.apply(args=due.args, task_id=OTHER)
        press(order, CONFIRMED)

        first, again = (
            (
                each.body,
                unescape(str(multipart_email(each).alternatives[0][0])),
            )
            for each in mail.outbox
        )
        assert [processing in part for part in first] == [True, True]
        assert [processing in part for part in again] == [False, False]
        assert [said in part for part in again] == [True, True]

    def test_a_delivery_with_no_date_on_record_names_none(self):
        completed = timezone.now()
        order = an_order(
            OrderStatus.COMPLETED,
            metadata=quiet("COMPLETED"),
            status_updated_at=completed,
        )
        press(order, "order.delivered")

        [message] = mail.outbox
        day = formats.date_format(
            timezone.localtime(completed), "SHORT_DATE_FORMAT"
        )
        for part in (
            message.body,
            str(multipart_email(message).alternatives[0][0]),
        ):
            assert "Date" not in part
            assert day not in part


@pytest.mark.parametrize(
    ("language", "words"),
    [
        (
            "en",
            (
                "the order's address changed after it was asked for. If the "
                "address is right now, send it again."
            ),
        ),
        (
            "el",
            (
                "η διεύθυνση της παραγγελίας άλλαξε στο μεταξύ. Αν τώρα είναι "
                "σωστή, στείλτε το ξανά."
            ),
        ),
    ],
)
def test_the_page_says_that_the_address_changed(client, language, words):
    order = a_shipped_order()
    run = press_with_no_worker(order, "order.shipped")
    Order.objects.filter(pk=order.pk).update(email=CORRECTED)
    run()

    with translation.override(language):
        url = reverse("admin:order_order_send_email_again", args=[order.pk])
        page = client.get(url, headers={"accept-language": language})

    assert words in unescape(page.content.decode())
