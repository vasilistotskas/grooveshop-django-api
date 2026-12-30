"""An act that waited (a queued task, a retry, a window left open) and finds
another receipt in force than the one it was asked about.

The table "Which receipt an act is about" of
``docs/order/fiscal-receipt-canceled.md``."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from celery.exceptions import Retry
from django.contrib.admin.sites import AdminSite
from django.utils import timezone

from emails.optout import address_hash
from order.accounting.open_cancel import held_without_a_mark
from order.admin.order import OrderAdmin
from order.communications.email_claim import OrderMark
from order.models import Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.refunds.service import RefundService
from order.tasks.credit_receipts import (
    issue_pending_credits,
    settle_canceled_receipt,
)
from order.tasks.mydata import (
    cancel_mydata_invoice,
    send_invoice_to_mydata,
)
from order.tasks.receipts import (
    INVOICE_EMAIL_SENT_FLAG,
    generate_order_invoice,
    issue_receipt_for_staff,
    send_invoice_email,
)
from order.tasks.returns import issue_return_receipt
from tests.integration.order.test_receipt_with_movement_cancel import (
    _admin_request,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    cancel_receipt_of,
    credits_of,
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.receipt_movement import order_notes
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("no_weasyprint"),
]

SEND = "order.accounting.mydata.client.MyDataClient.send_invoices"


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake, FakeStripeRefunds():
        yield fake


@pytest.fixture
def order(aade) -> Order:
    order = paid_receipt_order()
    registered_receipt_of(order)
    return Order.objects.get(pk=order.pk)


def _reissued(order: Order) -> tuple[Invoice, Invoice]:
    """The receipt of *order*, canceled in myDATA, and the one after it."""
    old = Invoice.objects.in_force().get(order=order)
    if old.mydata_status != MyDataStatus.CANCELED:
        assert cancel_receipt_of(order) is True
    assert issue_receipt_for_staff(order) is None
    new = Invoice.objects.in_force().get(order=order)
    assert (new.pk != old.pk, new.mydata_status) == (
        True,
        MyDataStatus.CONFIRMED,
    )
    old.refresh_from_db()
    return old, new


def _press(order: Order, action: str, **data) -> str:
    request = _admin_request(data)
    getattr(OrderAdmin(Order, AdminSite()), action)(request, object_id=order.pk)
    [said] = [str(message) for message in request._messages]
    return said


def _not_the_one_shown(new: Invoice) -> str:
    return (
        f"Nothing was done: the order's receipt is now {new.invoice_number}, "
        "and the window showed another. Open it again."
    )


class TestALateCancel:
    def _stands(self, aade, old: Invoice, new: Invoice) -> None:
        new.refresh_from_db()
        assert (new.mydata_status, new.has_open_cancel()) == (
            MyDataStatus.CONFIRMED,
            False,
        )
        assert aade.cancelled == [old.mydata_mark]

    def test_the_second_of_two_presses(self, aade, order):
        with patch.object(cancel_mydata_invoice, "delay") as queued:
            for _press_ in range(2):
                _press(
                    order,
                    "cancel_mydata_invoice_now",
                    receipt=order.invoice.pk,
                )
        first, second = (call.kwargs for call in queued.call_args_list)
        assert cancel_mydata_invoice(**first) is True
        old, new = _reissued(order)

        assert cancel_mydata_invoice(**second) is True

        self._stands(aade, old, new)

    def test_a_retry(self, aade, order):
        """AADE's answer was lost, staff pressed again and issued another, and
        then the first one's retry runs."""
        kept = []
        ask_again = cancel_mydata_invoice.signature_from_request

        def keep(*args, **kwargs):
            kept.append(ask_again(*args, **kwargs))
            return Mock()

        aade.lose_cancel_answers = True
        with patch.object(
            cancel_mydata_invoice, "signature_from_request", side_effect=keep
        ):
            with pytest.raises(Retry):
                cancel_mydata_invoice.apply(
                    kwargs={"receipt_id": order.invoice.pk}
                )
        [retry] = kept
        aade.lose_cancel_answers = False
        assert cancel_receipt_of(order) is True
        old, new = _reissued(order)

        assert retry.apply().get() is True

        self._stands(aade, old, new)

    def test_a_window_left_open(self, aade, order):
        shown = order.invoice.pk
        old, new = _reissued(order)

        with patch.object(cancel_mydata_invoice, "delay") as queued:
            said = _press(order, "cancel_mydata_invoice_now", receipt=shown)

        assert said == _not_the_one_shown(new)
        queued.assert_not_called()
        self._stands(aade, old, new)

    def test_a_window_whose_receipt_was_set_aside(self, aade, order):
        """The new one is not issued yet."""
        shown = order.invoice.pk
        Invoice.objects.update(superseded_at=timezone.now())

        assert _press(order, "cancel_mydata_invoice_now", receipt=shown) == (
            "Nothing was done: the receipt that the window showed is no "
            "longer the order's. Open it again."
        )

    def test_one_queued_by_the_release_before(self, aade, order):
        """It names an order, which could be the id of any receipt."""
        Invoice.objects.filter(order=order).update(id=order.pk)
        before = order_notes(order)

        with pytest.raises(TypeError):
            cancel_mydata_invoice.apply(args=[order.pk])

        assert aade.cancelled == []
        assert order_notes(order) == before


class TestALateActByTheOrder:
    """What goes by the receipt in force does the new one no harm."""

    @pytest.mark.parametrize(
        "task",
        [
            send_invoice_to_mydata,
            send_invoice_email,
            settle_canceled_receipt,
            issue_pending_credits,
            generate_order_invoice,
            issue_return_receipt,
        ],
        ids=lambda task: task.name.removeprefix("order.tasks."),
    )
    def test_it_changes_nothing(self, aade, order, mailoutbox, task):
        RefundService.refund_order(order, amount=eur("30.00"))
        credit = credits_of(order).get()
        RetailCredit.objects.update(mydata_status=MyDataStatus.CANCELED)
        old, new = _reissued(order)

        def state():
            return (
                list(
                    Invoice.objects.order_by("pk").values_list(
                        "pk", "mydata_status", "total", "superseded_at"
                    )
                ),
                list(credits_of(order).values_list("pk", "mydata_status")),
                len(aade.sent),
                aade.cancelled,
                len(mailoutbox),
            )

        before = state()
        assert new.total == eur("70.00")
        assert before[1] == [(credit.pk, MyDataStatus.CANCELED)]

        task(order.pk)

        assert state() == before
        assert old.superseded_at is not None

    def test_an_old_receipt_asked_for_again_is_not_the_new_one(
        self, aade, order, mailoutbox
    ):
        """Staff pressed "send again" of the old one. The new one is emailed by
        its own task, and not as a copy of itself."""
        mark = OrderMark(INVOICE_EMAIL_SENT_FLAG, pk=order.pk)
        mark.hand_to(order, "queued-for-the-old-one")
        _reissued(order)
        mailoutbox.clear()

        send_invoice_email.apply(
            args=[order.pk, address_hash(order.email)],
            task_id="queued-for-the-old-one",
        )

        assert mailoutbox == []


class TestSendingACanceledOne:
    def test_the_task_does_not_say_that_it_is_registered(self, aade, order):
        assert cancel_receipt_of(order) is True
        before = order_notes(order)

        assert send_invoice_to_mydata(order.pk) is False

        assert order_notes(order) == before

    def test_the_button_says_why_not(self, aade, order):
        assert cancel_receipt_of(order) is True

        with patch.object(send_invoice_to_mydata, "delay") as queued:
            said = _press(order, "send_invoice_to_mydata_now")

        assert said == (
            f"The receipt of order #{order.pk} was canceled in myDATA. Only "
            "you can issue another."
        )
        queued.assert_not_called()


def test_staff_say_that_the_receipt_they_saw_stands(aade, order):
    """Not the one after it, which was left to them as well meanwhile."""
    shown = order.invoice.pk
    _old, new = _reissued(order)
    then = timezone.now() - timedelta(days=2)
    Invoice.objects.filter(pk=new.pk).update(
        mydata_cancel_unanswered_at=then, cancel_held_for_staff_at=then
    )

    said = _press(order, "issue_credit_documents_now", receipt=shown)

    assert said == _not_the_one_shown(new)
    new.refresh_from_db()
    assert (new.mydata_cancel_unanswered_at, new.cancel_held_for_staff_at) == (
        then,
        then,
    )
    _press(order, "issue_credit_documents_now", receipt=new.pk)
    new.refresh_from_db()
    assert new.has_open_cancel() is False


@pytest.mark.parametrize(
    "action", ["issue_credit_documents_now", "cancel_mydata_invoice_now"]
)
def test_a_window_opened_before_the_first_receipt_showed_none(
    aade, order, action
):
    assert _press(order, action) == (
        f"Nothing was done: the order has receipt {order.invoice.invoice_number} "
        "now, and had none when the window was opened. Open it again."
    )
    assert aade.cancelled == []


def test_c4_staff_are_told_what_to_do_about_a_228(aade, order):
    """AADE holds the credit and does not list it. The button that the note
    names finds its MARK once it does."""
    refusal = (
        b'<?xml version="1.0" encoding="UTF-8"?><ResponseDoc><response>'
        b"<index>1</index><statusCode>ValidationError</statusCode><errors>"
        b"<error><message>uid exists</message><code>228</code></error>"
        b"</errors></response></ResponseDoc>"
    )
    with patch(SEND, return_value=refusal):
        RefundService.refund_order(order, amount=eur("30.00"))
    credit = credits_of(order).get()
    assert (credit.mydata_status, credit.mydata_error_code) == (
        MyDataStatus.REJECTED,
        "228",
    )

    [note] = [n for n in order_notes(order) if credit.mydata_uid in n]

    for named in (
        "«Έκδοση πιστωτικών παραστατικών (myDATA)»",
        credit.credit_number,
        credit.mydata_series,
        str(credit.mydata_aa),
        "uid exists",
    ):
        assert named in note
    assert "press “Issue credit documents (myDATA)” on the order" in (
        held_without_a_mark(credit, "uid exists")
    )
    aade.registered[credit.mydata_uid] = 400000000000999
    with patch(SEND, return_value=refusal):
        _press(order, "issue_credit_documents_now", receipt=order.invoice.pk)
    credit.refresh_from_db()
    assert (credit.mydata_status, credit.mydata_mark) == (
        MyDataStatus.CONFIRMED,
        400000000000999,
    )
