"""Staff send one of an order's emails again.

What an order offers (``emails_due``):

===============================================  ==============================
The order                                        Its emails
===============================================  ==============================
Card, not paid                                   none: it was never announced
Card, paid                                       payment confirmed
Card, part paid back                             payment confirmed, the refund
Card, all paid back, not shipped                 the refund
Cash on delivery, transfer; open                 order received
Transfer, paid back                              the refund
Its pay way deleted                              order received
Shipped, with a tracking number                  confirmation, shipped
Shipped, no tracking                             confirmation
Delivered                                        confirmation, delivered
Completed by staff                               confirmation, completed
Completed by itself, after "delivered"           confirmation, delivered
Canceled, returned, closed as refunded           that status's own
Canceled before it was announced                 none
Returned without a word to the customer          none
A registered receipt whose parcel left           the receipt, besides
A receipt not registered, or waiting             nothing more
A registered credit; one canceled in myDATA      the credit; nothing more
A refund the provider reported failed            nothing more
An email the store turned off                    not offered
A review reminder (marketing)                    never
===============================================  ==============================

A guest and an account get the same; the language is the order's.

What a press does:

===============================================  ==============================
The press                                        What goes out
===============================================  ==============================
One                                              one, to the address now
A second, from the same dialog                   nothing more
A second person's, from a dialog opened before   nothing more
While another task sends the email               nothing
Its task is gone for good                        one: the press takes it over
... and the old copy shows up after all          nothing more
... after the new send was given back: a press's nothing
... after the new send was given back: an event's one, which nobody had got
From a new dialog, once it was sent              one more
The address corrected since the dialog opened    nothing
An address that takes no email, or none          nothing, and what to do
An order whose customer's data was erased        nothing
The order moved on before the task ran           nothing, and a line that says so
===============================================  ==============================
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from functools import partial
from html import unescape
from unittest.mock import patch

import pytest
from celery.exceptions import Retry
from django.contrib.admin.models import LogEntry
from django.contrib.messages import get_messages
from django.core import mail
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import formats, timezone, translation
from djmoney.money import Money
from factory.django import mute_signals

from emails.models import EmailLog, EmailSuppression, EmailSwitch
from emails.optout import address_hash
from emails.status import Status
from order.admin.order import OrderAdmin
from order.communications.email_claim import NOT_DUE, NOTE_OF_EMAIL, SENT
from order.communications.send_again import (
    NotSentAgain,
    choice_of,
    emails_due,
    send_again,
    why_none,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.factories.payment_transaction import RefundTransactionFactory
from order.models import Order, OrderHistory, PaymentTransaction
from order.models.invoice import Invoice, MyDataStatus
from order.models.retail_credit import CreditReason, RetailCredit
from order.tasks.shipping_email import send_shipping_notification_email
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.models import DeferredDispatch
from tests.utils.concurrency import in_thread
from tests.utils.store_settings import switch_store_settings
from user.factories import UserAccountFactory

ADDRESS = "wrong@example.com"
CORRECTED = "right@example.com"
STAFF = "staff@example.com"
OTHER = "22222222-2222-4222-8222-222222222222"

_SHIPPING = "shipping_notification_email_sent"

_TRANSPORT = "emails.transport.EmailMultiAlternatives.send"

CASH = PaySettlement.COURIER_CASH
CARD = PaySettlement.ONLINE
TRANSFER = PaySettlement.OFFLINE_TRANSFER

UNPAID = PaymentStatus.PENDING
PAID = PaymentStatus.COMPLETED
BACK = PaymentStatus.REFUNDED
PART_BACK = PaymentStatus.PARTIALLY_REFUNDED

RECEIVED = "order.received"
CONFIRMED = "order.payment_confirmed"


@pytest.fixture(autouse=True)
def _english():
    with translation.override("en"):
        yield


@pytest.fixture(autouse=True)
def _pdf():
    with patch(
        "order.accounting.receipt_render.render_pdf_bytes",
        return_value=b"%PDF-rendered",
    ) as render:
        yield render


def _order(
    status=OrderStatus.PROCESSING, payment=PAID, settlement=CASH, **fields
):
    fields = {
        "status": status,
        "payment_status": payment,
        "payment_method": "stripe" if payment in (PAID, PART_BACK) else "",
        "pay_way": PayWayFactory(settlement=settlement),
        "confirmed_at": timezone.now(),
        "language_code": "en",
        "email": ADDRESS,
        "user": None,
        "tracking_number": "",
        "shipping_carrier": "",
        "metadata": {},
        "num_order_items": 0,
        **fields,
    }
    with mute_signals(post_save):
        return OrderFactory(**fields)


def _shipped(**fields):
    return _order(
        OrderStatus.SHIPPED,
        tracking_number="TRK-1",
        shipping_carrier="ELTA",
        **fields,
    )


def _refund(order, amount="10.00"):
    return RefundTransactionFactory(
        order=order,
        amount=Money(amount, "EUR"),
        charge__amount=Money("50.00", "EUR"),
    )


def _reverse(refund):
    """The provider reports later that *refund* failed."""
    PaymentTransaction.objects.create(
        order=refund.order,
        kind=PaymentTransactionKind.REFUND_REVERSAL,
        amount=refund.amount,
        provider=refund.provider,
        provider_reference=refund.provider_reference,
        charge=refund.charge,
    )


def _receipt(order, status=MyDataStatus.CONFIRMED, **fields):
    switch_store_settings(MYDATA_ENABLED=True)
    invoice = Invoice.objects.create(
        order=order,
        invoice_number="INV-1",
        issue_date=date(2026, 3, 15),
        mydata_status=status,
        mydata_mark=400000000000001
        if status == MyDataStatus.CONFIRMED
        else None,
        **fields,
    )
    invoice.document_file.save("receipt.pdf", ContentFile(b"%PDF-issued"))
    return invoice


def _credit(order, status=MyDataStatus.CONFIRMED):
    credit = RetailCredit.objects.create(
        order=order,
        invoice=order.invoice,
        reason=CreditReason.SETTLEMENT,
        credit_number="CRD-1",
        issue_date=date(2026, 3, 20),
        mydata_status=status,
        mydata_mark=400000000000002,
    )
    credit.document_file.save("credit.pdf", ContentFile(b"%PDF-credit"))
    return credit


def _due(order):
    order = Order.objects.select_related("pay_way").get(pk=order.pk)
    return emails_due(order)


def _keys(order):
    return [each.type_key for each in _due(order)]


def _quiet(*statuses):
    return {f"suppress_status_ws_{status}": True for status in statuses}


def _choices(order):
    order = Order.objects.select_related("pay_way").get(pk=order.pk)
    return {each.type_key: choice_of(order, each) for each in emails_due(order)}


def _press(order, type_key, choice=None):
    """The answer to a dialog opened now, or to one opened before. Its task
    runs at once (``tests/conftest.py``)."""
    return send_again(order.pk, choice or _choices(order)[type_key], by=STAFF)


def _press_with_no_worker(order, type_key):
    """A press whose task no worker has taken yet: how to run it, under the
    id the press chose."""
    with patch(
        "order.communications.send_again.tenant_celery.dispatch_on_commit"
    ) as queued:
        _press(order, type_key)
    task, args, kwargs = queued.call_args.args
    return partial(
        task.apply,
        args=args,
        kwargs=kwargs,
        task_id=queued.call_args.kwargs["task_id"],
    )


def _sent_to():
    return [address for message in mail.outbox for address in message.to]


def _lines(order):
    return [
        row.new_value
        for row in OrderHistory.objects.filter(
            order=order, new_value__has_key=NOTE_OF_EMAIL
        ).order_by("pk")
    ]


def _hold(address):
    return EmailSuppression.objects.create(
        address_hash=address_hash(address),
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        scope=EmailSuppression.Scope.ALL,
    )


@pytest.mark.django_db
class TestWhatAnOrderOffers:
    @pytest.mark.parametrize(
        ("made", "offered"),
        [
            (
                {
                    "status": OrderStatus.PENDING,
                    "payment": UNPAID,
                    "settlement": CARD,
                    "confirmed_at": None,
                },
                [],
            ),
            ({"settlement": CARD}, [CONFIRMED]),
            ({"settlement": CARD, "payment": PART_BACK}, [CONFIRMED]),
            ({"settlement": CARD, "payment": BACK}, []),
            ({"payment": UNPAID, "status": OrderStatus.PENDING}, [RECEIVED]),
            ({"payment": UNPAID, "settlement": TRANSFER}, [RECEIVED]),
            ({"payment": PAID, "settlement": TRANSFER}, [RECEIVED]),
            ({"payment": BACK, "settlement": TRANSFER}, []),
            ({"payment": UNPAID, "pay_way": None}, [RECEIVED]),
            ({"status": OrderStatus.SHIPPED}, [RECEIVED]),
            (
                {
                    "status": OrderStatus.SHIPPED,
                    "tracking_number": "TRK-1",
                    "shipping_carrier": "ELTA",
                },
                [RECEIVED, "order.shipped"],
            ),
            (
                {
                    "status": OrderStatus.DELIVERED,
                    "tracking_number": "TRK-1",
                    "shipping_carrier": "ELTA",
                },
                [RECEIVED, "order.delivered"],
            ),
            (
                {"status": OrderStatus.COMPLETED},
                [RECEIVED, "order.completed"],
            ),
            (
                {
                    "status": OrderStatus.COMPLETED,
                    "metadata": _quiet("COMPLETED"),
                },
                [RECEIVED, "order.delivered"],
            ),
            (
                {
                    "status": OrderStatus.COMPLETED,
                    "metadata": _quiet("COMPLETED", "DELIVERED"),
                },
                [RECEIVED],
            ),
            (
                {
                    "status": OrderStatus.CANCELED,
                    "payment": PaymentStatus.CANCELED,
                },
                ["order.canceled"],
            ),
            (
                {
                    "status": OrderStatus.CANCELED,
                    "payment": PaymentStatus.CANCELED,
                    "confirmed_at": None,
                    "metadata": _quiet("CANCELED"),
                },
                [],
            ),
            ({"status": OrderStatus.RETURNED}, ["order.returned"]),
            (
                {
                    "status": OrderStatus.RETURNED,
                    "metadata": _quiet("RETURNED"),
                },
                [],
            ),
            (
                {"status": OrderStatus.REFUNDED, "payment": BACK},
                ["order.status_refunded"],
            ),
        ],
    )
    @pytest.mark.parametrize("account", [False, True])
    def test_by_its_state(self, made, offered, account):
        if account:
            made = {**made, "user": UserAccountFactory()}

        assert _keys(_order(**made)) == offered

    def test_each_refund_that_stands(self):
        order = _order(settlement=CARD, payment=PART_BACK)
        _refund(order, "10.00")
        _reverse(_refund(order, "20.00"))

        assert [(each.type_key, each.about) for each in _due(order)] == [
            (CONFIRMED, ""),
            ("order.refunded", "€10.00"),
        ]

    @pytest.mark.parametrize(
        ("status", "receipt", "offered"),
        [
            (MyDataStatus.CONFIRMED, {}, [("order.receipt_issued", "INV-1")]),
            (MyDataStatus.PENDING, {}, []),
            (MyDataStatus.REJECTED, {}, []),
            # Issued before the pickup, and the parcel has not left.
            (
                MyDataStatus.CONFIRMED,
                {"movement": {"dispatch_date": "2026-03-15"}},
                [],
            ),
        ],
    )
    def test_a_receipt_the_customer_may_have(self, status, receipt, offered):
        order = _order(shipped_at=None if receipt else timezone.now())
        _receipt(order, status, **receipt)

        assert [(each.type_key, each.about) for each in _due(order)] == [
            (RECEIVED, ""),
            *offered,
        ]

    @pytest.mark.parametrize(
        ("status", "offered"),
        [
            (MyDataStatus.CONFIRMED, ["CRD-1"]),
            (MyDataStatus.CANCELED, []),
        ],
    )
    def test_a_registered_credit(self, status, offered):
        order = _shipped()
        _receipt(order)
        _credit(order, status)

        assert [
            each.about
            for each in _due(order)
            if each.type_key == "order.credit_issued"
        ] == offered

    def test_not_one_the_store_turned_off(self):
        EmailSwitch.objects.create(type_key="order.delivered")

        assert _keys(_order(OrderStatus.DELIVERED)) == [RECEIVED]


@pytest.mark.django_db
class TestOnePress:
    def test_it_goes_to_the_corrected_address(self):
        """The case of the issue: the first one failed, staff correct the
        address, and the customer is told."""
        order = _shipped()
        with patch(_TRANSPORT, side_effect=OSError("relay down")):
            send_shipping_notification_email.apply(
                args=[order.pk], retries=3, task_id=OTHER
            )
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        _press(order, "order.shipped")

        assert _sent_to() == [CORRECTED]
        [shipped] = [e for e in _due(order) if e.type_key == "order.shipped"]
        assert (shipped.state, shipped.last.status, shipped.last.to) == (
            SENT,
            Status.SENT,
            CORRECTED,
        )
        name = "shipping_notification_email_sent"
        assert [
            (line[NOTE_OF_EMAIL], line["to"], line.get("status"))
            for line in _lines(order)
        ] == [
            (name, ADDRESS, "failed"),
            (name, CORRECTED, None),
            (name, CORRECTED, "sent"),
        ]
        assert _lines(order)[1]["by"] == STAFF
        assert (
            EmailLog.objects.get(uuid=_lines(order)[2]["log"]).status
            == Status.SENT
        )

    @pytest.mark.parametrize("language", ["el", "en"])
    @pytest.mark.parametrize(
        ("make", "type_key", "said"),
        [
            (
                lambda language: _order(payment=UNPAID, language_code=language),
                RECEIVED,
                {
                    "en": "We are sending you the confirmation of the order "
                    "you placed on ",
                    "el": "Σας στέλνουμε ξανά την επιβεβαίωση της παραγγελίας "
                    "που κάνατε στις ",
                },
            ),
            (
                lambda language: _shipped(language_code=language),
                "order.shipped",
                {
                    "en": "It shows your order as it is today.",
                    "el": "Δείχνει την παραγγελία σας όπως είναι σήμερα.",
                },
            ),
            *(
                (
                    lambda language, status=status: _order(
                        status, language_code=language
                    ),
                    type_key,
                    {
                        "en": "It shows your order as it is today.",
                        "el": "Δείχνει την παραγγελία σας όπως είναι σήμερα.",
                    },
                )
                for status, type_key in (
                    (OrderStatus.DELIVERED, "order.delivered"),
                    (OrderStatus.COMPLETED, "order.completed"),
                    (OrderStatus.CANCELED, "order.canceled"),
                    (OrderStatus.RETURNED, "order.returned"),
                    (OrderStatus.REFUNDED, "order.status_refunded"),
                )
            ),
        ],
    )
    def test_the_email_says_so_in_the_orders_language(
        self, make, type_key, said, language
    ):
        order = make(language)
        _press(order, type_key)

        [message] = mail.outbox
        assert said[language] in message.body
        assert said[language] in unescape(message.alternatives[0].content)

    def test_a_first_send_does_not_say_so(self):
        order = _shipped()
        send_shipping_notification_email.apply(args=[order.pk])

        [message] = mail.outbox
        assert "We are sending you this email again" not in (
            message.body + message.alternatives[0].content
        )

    def test_a_refunds_email_is_of_the_same_refund(self):
        order = _order(OrderStatus.RETURNED, PART_BACK, CARD)
        _refund(order, "10.00")
        _press(order, "order.refunded")

        [message] = mail.outbox
        assert "It is about the same refund, not a second one." in message.body
        assert "Amount refunded: €10.00" in message.body

    @pytest.mark.parametrize(
        ("type_key", "name", "content"),
        [
            ("order.receipt_issued", "INV-1.pdf", b"%PDF-issued"),
            ("order.credit_issued", "CRD-1.pdf", b"%PDF-credit"),
        ],
    )
    def test_a_document_is_the_one_already_issued(
        self, _pdf, type_key, name, content
    ):
        order = _shipped()
        _receipt(order)
        _credit(order)
        _press(order, type_key)

        [message] = mail.outbox
        assert (
            "The attached document is the one already issued, not a new one."
            in message.body
        )
        [attachment] = message.attachments
        assert (attachment.filename, attachment.content) == (name, content)
        _pdf.assert_not_called()

    def test_the_delivery_keeps_its_date_after_the_order_completed(self):
        order = _order(
            OrderStatus.COMPLETED,
            metadata=_quiet("COMPLETED"),
            status_updated_at=timezone.now(),
        )
        moved = OrderHistory.log_status_change(
            order, OrderStatus.SHIPPED, OrderStatus.DELIVERED
        )
        OrderHistory.objects.filter(pk=moved.pk).update(
            created_at=timezone.now() - timedelta(days=9)
        )
        moved.refresh_from_db()
        _press(order, "order.delivered")

        day = formats.date_format(
            timezone.localtime(moved.created_at), "SHORT_DATETIME_FORMAT"
        )
        assert f"Date: {day}\n" in mail.outbox[0].body


@pytest.mark.django_db
class TestTheClaimIsTheGate:
    def test_two_presses_of_one_dialog(self):
        order = _shipped()
        choice = _choices(order)["order.shipped"]

        _press(order, "order.shipped", choice)
        with pytest.raises(NotSentAgain, match="changed since you opened"):
            _press(order, "order.shipped", choice)

        assert _sent_to() == [ADDRESS]

    def test_a_press_before_the_first_has_left(self):
        """The task is queued and no worker took it yet: a dialog opened now
        is refused by the mark, not by what it shows."""
        order = _shipped()
        _press_with_no_worker(order, "order.shipped")

        with pytest.raises(NotSentAgain, match="already on its way out"):
            _press(order, "order.shipped")

        assert len(_lines(order)) == 1

    def test_a_new_dialog_after_it_was_sent_sends_one_more(self):
        order = _shipped()
        for _time in range(2):
            _press(order, "order.shipped")

        assert _sent_to() == [ADDRESS, ADDRESS]

    @pytest.mark.parametrize("type_key", [RECEIVED, "order.shipped"])
    def test_the_events_own_task_stands_down(self, type_key):
        """The press took the claim: the task an event queues meanwhile does
        not send beside it."""
        order = _shipped()
        run = _press_with_no_worker(order, type_key)
        [due] = [each for each in _due(order) if each.type_key == type_key]

        due.task.apply(args=due.args, task_id=OTHER)
        assert _sent_to() == []

        run()
        assert _sent_to() == [ADDRESS]

    def test_a_killed_worker_and_a_retry_send_one(self):
        order = _shipped()
        run = _press_with_no_worker(order, "order.shipped")

        with (
            patch(_TRANSPORT, side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            run()
        assert _sent_to() == []
        run()
        run()

        assert _sent_to() == [ADDRESS]
        assert "again" in mail.outbox[0].body.splitlines()[0]

    @pytest.mark.parametrize("sent_before", [False, True])
    def test_a_confirmation_that_fails_keeps_what_was_known(self, sent_before):
        """``confirmation_email_sent_at`` says that the order was announced,
        also when a later send fails."""
        stamp = {"confirmation_email_sent_at": "2026-12-01T10:00:00+00:00"}
        order = _order(metadata=stamp if sent_before else {})
        run = _press_with_no_worker(order, RECEIVED)
        [due] = _due(order)
        assert due.being_sent

        with patch(_TRANSPORT, side_effect=OSError("relay down")):
            run(retries=3)

        assert Order.objects.get(pk=order.pk).metadata == (
            stamp if sent_before else {}
        )
        [due] = _due(order)
        assert (due.being_sent, due.last.status) == (False, Status.FAILED)

    def test_the_choice_is_only_of_what_is_due(self):
        order = _order(OrderStatus.PROCESSING)
        forged = f"shipping_notification_email_sent:0:{ADDRESS}"

        with pytest.raises(NotSentAgain):
            send_again(order.pk, forged, by=STAFF)

        assert _lines(order) == []

    def test_an_address_corrected_since_the_dialog_opened(self):
        order = _shipped()
        choice = _choices(order)["order.shipped"]
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)

        with pytest.raises(NotSentAgain, match="changed since you opened"):
            send_again(order.pk, choice, by=STAFF)

        assert _lines(order) == []


def _hours_later(hours):
    return patch(
        "order.communications.email_claim.timezone.now",
        return_value=timezone.now() + timedelta(hours=hours),
    )


@pytest.mark.django_db
class TestATaskThatIsGone:
    """Its worker could not run it, the hard limit ended it, or its publish
    was dropped: nothing gives the mark back."""

    #: The hard limit of one try and the wait for the next: 30 and 5 minutes.
    LONGEST = timedelta(minutes=35)

    @pytest.mark.parametrize(
        ("past", "abandoned"),
        [(timedelta(seconds=-5), False), (timedelta(seconds=5), True)],
    )
    @pytest.mark.parametrize("type_key", [RECEIVED, "order.refunded"])
    def test_how_long_a_live_task_can_be_silent(
        self, type_key, past, abandoned
    ):
        order = _shipped()
        _refund(order)
        _press_with_no_worker(order, type_key)
        now = timezone.now()

        with patch(
            "order.communications.email_claim.timezone.now",
            return_value=now + self.LONGEST + past,
        ):
            [due] = [e for e in _due(order) if e.type_key == type_key]

        assert (due.abandoned, due.being_sent) == (abandoned, not abandoned)

    @pytest.mark.parametrize("type_key", ["order.shipped", "order.refunded"])
    def test_every_try_counts_anew(self, type_key):
        order = _shipped()
        _refund(order)
        run = _press_with_no_worker(order, type_key)

        with (
            _hours_later(1),
            patch(_TRANSPORT, side_effect=OSError("relay down")),
            pytest.raises(Retry),
        ):
            run()
        with _hours_later(1.5):
            [due] = [e for e in _due(order) if e.type_key == type_key]

        assert due.being_sent

    def test_one_kept_while_the_broker_is_down_is_still_there(self):
        """A press on another email keeps no other task."""
        order = _shipped()
        with patch("tenant.celery._broker_known_down", return_value=True):
            send_again(order.pk, _choices(order)["order.shipped"], by=STAFF)
        assert DeferredDispatch.objects.count() == 1
        _press_with_no_worker(order, RECEIVED)

        with _hours_later(48):
            assert {e.type_key: e.being_sent for e in _due(order)} == {
                RECEIVED: False,
                "order.shipped": True,
            }
            DeferredDispatch.objects.all().delete()
            assert [e.being_sent for e in _due(order)] == [False, False]

    def test_a_press_takes_it_over_and_the_old_copy_stands_down(self):
        order = _shipped()
        old = _press_with_no_worker(order, "order.shipped")

        with _hours_later(1):
            _press(order, "order.shipped")
        assert _sent_to() == [ADDRESS]

        old()
        assert _sent_to() == [ADDRESS]

    def test_the_old_copy_stands_down_before_the_new_one_ran(self):
        order = _shipped()
        old = _press_with_no_worker(order, "order.shipped")
        with _hours_later(1):
            new = _press_with_no_worker(order, "order.shipped")

        old()
        assert _sent_to() == []

        new()
        assert _sent_to() == [ADDRESS]

    def test_the_old_copy_does_not_take_what_the_new_one_gave_back(self):
        """Nobody has the email then, and an event's task would take it: the
        one staff asked for sends only while the mark holds its own id."""
        order = _shipped()
        old = _press_with_no_worker(order, "order.shipped")
        with _hours_later(1):
            new = _press_with_no_worker(order, "order.shipped")
        with patch(_TRANSPORT, side_effect=OSError("relay down")):
            new(retries=3)
        [shipped] = [e for e in _due(order) if e.type_key == "order.shipped"]
        assert (shipped.state, shipped.last.status) == (None, Status.FAILED)

        old()

        assert _sent_to() == []

    def test_an_events_old_copy_sends_the_one_nobody_got(self):
        order = _shipped()
        [due] = [e for e in _due(order) if e.type_key == "order.shipped"]
        with (
            patch(_TRANSPORT, side_effect=SystemExit),
            pytest.raises(SystemExit),
        ):
            due.task.apply(args=due.args, task_id=OTHER)
        with _hours_later(1):
            new = _press_with_no_worker(order, "order.shipped")
        with patch(_TRANSPORT, side_effect=OSError("relay down")):
            new(retries=3)

        for _copy in range(2):
            due.task.apply(args=due.args, task_id=OTHER)

        assert _sent_to() == [ADDRESS]

    def test_one_taken_by_a_release_that_wrote_no_time(self):
        """Taking it saved the order, so it is no newer than that."""
        order = _shipped(metadata={"shipping_notification_email_sent": OTHER})
        for hours, being_sent in ((0.5, True), (1, False)):
            Order.objects.filter(pk=order.pk).update(
                updated_at=timezone.now() - timedelta(hours=hours)
            )
            [due] = [e for e in _due(order) if e.type_key == "order.shipped"]
            assert due.being_sent is being_sent


@pytest.mark.django_db
class TestTheOrderMovedOnBeforeTheTaskRan:
    @pytest.mark.parametrize(
        ("make", "type_key", "change"),
        [
            (_order, RECEIVED, {"status": OrderStatus.CANCELED}),
            (_shipped, "order.shipped", {"tracking_number": ""}),
            (
                partial(_order, OrderStatus.DELIVERED),
                "order.delivered",
                {"status": OrderStatus.RETURNED},
            ),
        ],
    )
    def test_nothing_goes_and_the_order_says_why(self, make, type_key, change):
        order = make()
        run = _press_with_no_worker(order, type_key)
        Order.objects.filter(pk=order.pk).update(**change)

        run()

        assert _sent_to() == []
        assert [line.get("status") for line in _lines(order)] == [
            None,
            NOT_DUE,
        ]
        assert Order.objects.get(pk=order.pk).metadata == {}

    def test_a_refund_that_failed_since(self):
        order = _order(settlement=CARD, payment=PART_BACK)
        refund = _refund(order)
        run = _press_with_no_worker(order, "order.refunded")
        _reverse(refund)

        run()

        assert _sent_to() == []
        assert _lines(order)[-1]["status"] == NOT_DUE

    @pytest.mark.parametrize(
        ("type_key", "model"),
        [
            ("order.receipt_issued", Invoice),
            ("order.credit_issued", RetailCredit),
        ],
    )
    def test_a_document_canceled_in_mydata_since(self, type_key, model):
        order = _shipped()
        _receipt(order)
        _credit(order)
        run = _press_with_no_worker(order, type_key)
        model.objects.filter(order=order).update(
            mydata_status=MyDataStatus.CANCELED
        )

        run()

        assert _sent_to() == []
        assert _lines(order)[-1]["status"] == NOT_DUE

    @pytest.mark.parametrize("held", [{}, {_SHIPPING: OTHER}])
    def test_an_events_own_email_that_waits_leaves_no_line(self, held):
        """The shipping email is asked for before its order ships, and a retry
        gives it back when the voucher was canceled meanwhile."""
        order = _order(
            tracking_number="TRK-1", shipping_carrier="ELTA", metadata=held
        )

        send_shipping_notification_email.apply(args=[order.pk], task_id=OTHER)

        assert (_sent_to(), _lines(order)) == ([], [])
        assert Order.objects.get(pk=order.pk).metadata == {}


@pytest.mark.django_db(transaction=True)
def test_two_people_press_at_the_same_moment():
    """On two real connections: the second waits for the first's lock, then
    finds the email taken."""
    order = _shipped()
    choice = _choices(order)["order.shipped"]
    refused: list[str] = []
    failures: list[BaseException] = []

    def second() -> None:
        with translation.override("en"):
            try:
                send_again(order.pk, choice, by="other@example.com")
            except NotSentAgain as why:
                refused.append(str(why))

    with transaction.atomic():
        send_again(order.pk, choice, by=STAFF)
        worker = in_thread(second, failures)
        assert worker.blocked_within(10), failures
    worker.finish(10)

    assert failures == []
    assert len(refused) == 1
    assert _sent_to() == [ADDRESS]


@pytest.mark.django_db
class TestAnAddressThatCannotBeWrittenTo:
    @pytest.mark.parametrize(
        ("change", "said"),
        [
            ({"email": ""}, "This order has no email address. Write it under"),
            (
                {"personal_data_erased_at": timezone.now()},
                "The customer's personal data has been erased",
            ),
        ],
    )
    def test_none_or_nobody(self, change, said):
        order = _shipped()
        Order.objects.filter(pk=order.pk).update(**change)

        with pytest.raises(NotSentAgain, match=said):
            send_again(order.pk, _choices(order)["order.shipped"], by=STAFF)

        assert _lines(order) == []

    def test_one_that_takes_no_email_until_it_is_corrected(self):
        order = _shipped()
        _hold(ADDRESS)

        with pytest.raises(NotSentAgain) as why:
            send_again(order.pk, _choices(order)["order.shipped"], by=STAFF)

        assert str(why.value) == (
            f"The address {ADDRESS} does not take email: an earlier message "
            "to it came back, so nothing more is sent there. If it is wrong, "
            "correct it under “Customer Information”, save the order and try "
            "again. If it is right, ask the platform's support to unblock it."
        )
        assert _lines(order) == []

        Order.objects.filter(pk=order.pk).update(email=CORRECTED)
        _press(order, "order.shipped")
        assert _sent_to() == [CORRECTED]

    def test_a_spam_complaint_stops_no_order_email(self):
        order = _shipped()
        hold = _hold(ADDRESS)
        EmailSuppression.objects.filter(pk=hold.pk).update(
            scope=EmailSuppression.Scope.MARKETING
        )

        assert why_none(order, _due(order)) is None

    def test_an_automatic_email_it_stops_is_a_line_of_the_order(self):
        order = _shipped()
        _hold(ADDRESS)
        send_shipping_notification_email.apply(args=[order.pk])

        [line] = _lines(order)
        log = EmailLog.objects.get(status=Status.SKIPPED_SUPPRESSED)
        assert (line["to"], line["status"], line["log"]) == (
            ADDRESS,
            "skipped_suppressed",
            str(log.uuid),
        )


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


@pytest.fixture
def client(db):
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True, email=STAFF),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    return client


def _url(order):
    return reverse("admin:order_order_send_email_again", args=[order.pk])


def _text(page):
    shown = re.sub(r"<[^>]+>", " ", page.content.decode())
    return " ".join(unescape(shown).split())


@pytest.mark.django_db
class TestThePage:
    def test_the_order_offers_it(self, client):
        order = _shipped()
        page = client.get(reverse("admin:order_order_change", args=[order.pk]))

        assert _url(order) in [
            each.get("path") for each in page.context["actions_detail"]
        ]

    def test_who_may_not_change_orders_does_not(self, client):
        order = _shipped()
        choice = _choices(order)["order.shipped"]
        with patch.object(
            OrderAdmin, "has_change_permission", return_value=False
        ):
            opened = client.get(_url(order))
            answered = client.post(
                _url(order), {"_form_submitted": "on", "email": choice}
            )

        assert (opened.status_code, answered.status_code) == (403, 403)
        assert _lines(order) == []

    @pytest.mark.parametrize(
        ("status", "words"),
        [
            (Status.SENT, "."),
            (Status.DELIVERED, ", and delivered."),
            (Status.BOUNCED, ", and came back: it did not arrive."),
        ],
    )
    def test_the_dialog_says_how_each_went(self, client, status, words):
        order = _shipped()
        send_shipping_notification_email.apply(args=[order.pk])
        EmailLog.objects.update(status=status)
        Order.objects.filter(pk=order.pk).update(email=CORRECTED)
        [line] = OrderHistory.objects.filter(
            order=order, new_value__has_key=NOTE_OF_EMAIL
        )
        when = formats.date_format(
            timezone.localtime(line.created_at), "SHORT_DATETIME_FORMAT"
        )
        shown = _text(client.get(_url(order)))

        assert (
            f"It goes to the order's address as it is now: {CORRECTED}" in shown
        )
        assert (
            "Order received Not sent yet. "
            f"Order shipped Sent on {when} to {ADDRESS}{words}"
        ) in shown

    def test_one_sent_before_the_order_kept_a_record(self, client):
        order = _shipped(
            metadata={"shipping_notification_email_sent": True},
        )

        assert (
            "It was sent earlier, or your store had it turned off then: there "
            "is no record here of when and where to."
        ) in _text(client.get(_url(order)))

    def test_an_answer_sends_and_says_where_to(self, client):
        order = _shipped()
        choice = _choices(order)["order.shipped"]
        answer = client.post(
            _url(order), {"_form_submitted": "on", "email": choice}
        )

        assert answer.headers["HX-Redirect"] == reverse(
            "admin:order_order_change", args=[order.pk]
        )
        assert [str(m) for m in get_messages(answer.wsgi_request)] == [
            (
                f"“Order shipped” is on its way to {ADDRESS}. Open “Send an "
                "email again” in a while to see how it went."
            )
        ]
        assert _sent_to() == [ADDRESS]
        assert LogEntry.objects.get().change_message == (
            "Asked for the email order.shipped again"
        )

    def test_an_answer_to_an_old_dialog_shows_the_emails_as_they_are(
        self, client
    ):
        order = _shipped()
        choice = _choices(order)["order.shipped"]
        send_shipping_notification_email.apply(args=[order.pk])
        mail.outbox.clear()

        answer = client.post(
            _url(order), {"_form_submitted": "on", "email": choice}
        )

        shown = _text(answer)
        assert "HX-Redirect" not in answer.headers
        assert "Nothing was sent: this changed since you opened it." in shown
        assert "Order shipped Sent on " in shown
        assert _sent_to() == []

    def test_an_email_on_its_way_is_not_sent_beside(self, client):
        order = _shipped()
        _press_with_no_worker(order, "order.shipped")
        assert "Order shipped On its way out now." in _text(
            client.get(_url(order))
        )

        answer = client.post(
            _url(order),
            {
                "_form_submitted": "on",
                "email": _choices(order)["order.shipped"],
            },
        )

        assert [str(m) for m in get_messages(answer.wsgi_request)] == [
            "Nothing was sent: this email is already on its way out."
        ]

    @pytest.mark.parametrize(
        ("make", "said"),
        [
            (
                lambda: _order(
                    OrderStatus.PENDING, UNPAID, CARD, confirmed_at=None
                ),
                "This order has no email to send again as it is now.",
            ),
            (
                lambda: _shipped(email=""),
                "This order has no email address.",
            ),
        ],
    )
    def test_with_nothing_to_send_it_says_why(self, client, make, said):
        page = client.get(_url(make()))

        assert said in _text(page)
        assert "Send again" not in _text(page)

    def test_one_whose_task_is_gone_did_not_go_out(self, client):
        order = _shipped()
        _press_with_no_worker(order, "order.shipped")

        with _hours_later(1):
            shown = _text(client.get(_url(order)))

        assert (
            "Order shipped It did not go out: the system stopped before it "
            "was sent."
        ) in shown

    @pytest.mark.parametrize(
        ("language", "asked", "ended"),
        [
            (
                "en",
                (
                    "{by} asked for the email “Receipt issued: INV-1” to be sent "
                    "again, to {to}."
                ),
                "“Receipt issued: INV-1”: Sent on {when} to {to}.",
            ),
            (
                "el",
                (
                    "Ο χρήστης {by} ζήτησε να σταλεί ξανά το email «Εκδόθηκε "
                    "απόδειξη: INV-1», στη διεύθυνση {to}."
                ),
                (
                    "«Εκδόθηκε απόδειξη: INV-1»: Στάλθηκε στις {when} στη "
                    "διεύθυνση {to}."
                ),
            ),
        ],
    )
    def test_the_history_reads_in_the_pages_language(
        self, client, language, asked, ended
    ):
        order = _shipped()
        _receipt(order)
        _press(order, "order.receipt_issued")
        OrderHistory.log_note(order, "Written before emails had notes")
        sent = OrderHistory.objects.get(
            order=order, new_value__status=Status.SENT
        )
        with translation.override(language):
            url = reverse("admin:order_order_change", args=[order.pk])
            when = formats.date_format(
                timezone.localtime(sent.created_at), "SHORT_DATETIME_FORMAT"
            )
            page = _text(client.get(url, headers={"accept-language": language}))

        for line in (asked, ended):
            assert line.format(by=STAFF, to=ADDRESS, when=when) in page
        assert "Written before emails had notes" in page
