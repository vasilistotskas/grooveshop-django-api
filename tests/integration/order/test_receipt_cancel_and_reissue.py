"""A receipt canceled in myDATA: what of it has to be canceled first (#1507),
and the receipt staff issue in its place (#1508).

Each test names the rows it holds of ``docs/order/fiscal-receipt-canceled.md``."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext

from core.utils.i18n import store_language
from order.accounting.credit_documents import create_pending_credits
from order.accounting.invoicing import generate_invoice
from order.accounting.mydata.exceptions import MyDataTransportError
from order.accounting.open_cancel import in_force_of, what_to_cancel_first
from order.admin.order import OrderAdmin
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.service import OrderLifecycleService
from order.models import CreditAllocation, Invoice, Order, RetailCredit
from order.models.invoice import MyDataStatus
from order.models.return_receipt import ReturnReceipt
from order.refunds.service import RefundService
from order.tasks.credit_receipts import (
    issue_pending_credits,
    settle_canceled_receipt,
)
from order.tasks.mydata import (
    cancel_mydata_credit,
    cancel_mydata_invoice,
    decide_unanswered_cancel,
    retry_receipts_with_mydata,
    send_credit_to_mydata,
)
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import generate_order_invoice
from tests.integration.order.test_receipt_with_movement_cancel import (
    _admin_request,
)
from tests.integration.order.test_return_receipt import _shipped_acs
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    cancel_receipt_of,
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.receipt_movement import (
    acs_order,
    issue_receipt_of,
    order_notes,
)
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("no_weasyprint"),
]

ASKED_FOR = (
    "Receipt %(receipt)s was canceled in myDATA, and staff asked for another in "
    "its place."
)
VAT = (
    "The VAT of the sale is due for the period the parcel left (%(date)s). If "
    "the new receipt is in a later VAT period, leave its VAT out of the return "
    "of that period, and keep it in the return of the period the parcel left."
)
CONFIRMED = MyDataStatus.CONFIRMED
CANCELED = MyDataStatus.CANCELED
SEND = "order.accounting.mydata.client.MyDataClient.send_invoices"


def _left() -> str:
    """The note after a cancel, while the sale owes another receipt."""
    return _noted(
        "The sale has no receipt now. If it took place, press “%(action)s”: "
        "the new receipt is for what the store keeps. What was paid back is "
        "taken off it, and needs no credit document.",
        action="Issue receipt (myDATA)",
    )


def _none_follows(why: str, order: Order) -> str:
    with translation.override(store_language()):
        return gettext("No other receipt is issued. %(why)s") % {
            "why": gettext(why) % {"order_id": order.pk}
        }


def _noted(note: str, **names: str) -> str:
    """*note* as the order's history has it, in the store's language."""
    with translation.override(store_language()):
        return gettext(note) % {
            name: gettext(value) for name, value in names.items()
        }


@pytest.fixture
def aade():
    with mydata_enabled(), FakeAade() as fake, FakeStripeRefunds():
        yield fake


@pytest.fixture
def by_hand():
    """A store that issues by hand: nothing happens by itself."""
    with (
        mydata_enabled(auto_submit=False),
        FakeAade() as fake,
        FakeStripeRefunds(),
    ):
        yield fake


def _now(order: Order) -> Order:
    return Order.objects.get(pk=order.pk)


def _receipts(order: Order) -> list[tuple[Decimal, bool, str]]:
    return [
        (row.total.amount, row.superseded_at is None, row.mydata_status)
        for row in Invoice.objects.filter(order=order).order_by("pk")
    ]


def _press(order: Order, action: str) -> str:
    request = _admin_request(shows=_now(order))
    getattr(OrderAdmin(Order, AdminSite()), action)(request, object_id=order.pk)
    [said] = [str(message) for message in request._messages]
    return said


def _issue(order: Order) -> str:
    return _press(order, "issue_receipt_now")


def _scheduled(order: Order) -> str:
    return f"Scheduled the receipt for order #{order.pk}."


def _refunded(amount: str | None = "30.00") -> tuple[Order, Invoice]:
    """A sale of 100 that shipped, its receipt registered, and then paid back
    (*amount*, ``None``: all of it)."""
    order = paid_receipt_order()
    invoice = registered_receipt_of(order)
    RefundService.refund_order(order, amount=eur(amount) if amount else None)
    return _now(order), invoice


def _cancel_first(documents: str) -> str:
    return (
        f"In force in myDATA for the receipt: {documents}. Cancel that there "
        "first, from its own page."
    )


ONLY_UNUSED = (
    " Only what the customer was never given may be canceled. If they were "
    "given the receipt or the credit, cancel neither: the credit already "
    "corrects the receipt."
)


class TestWhatIsCanceledFirst:
    def _refused(self, aade, order: Order, invoice: Invoice, why: str) -> None:
        """By the button, and by a task that was queued before."""
        with patch.object(cancel_mydata_invoice, "delay") as queued:
            assert _press(order, "cancel_mydata_invoice_now") == why
        queued.assert_not_called()

        assert cancel_receipt_of(order) is False

        assert aade.cancelled == []
        invoice.refresh_from_db()
        assert (invoice.mydata_status, invoice.has_open_cancel()) == (
            CONFIRMED,
            False,
        )
        with translation.override(store_language()):
            noted = gettext(
                "%(receipt)s was not canceled in myDATA. %(why)s"
            ) % {
                "receipt": invoice.invoice_number,
                "why": what_to_cancel_first(in_force_of(invoice)),
            }
        assert noted in order_notes(order)

    @pytest.mark.parametrize("open_cancel", [False, True])
    def test_c2_c3_a_registered_credit(self, aade, open_cancel):
        order, invoice = _refunded()
        credit = credits_of(order).get()
        assert credit.mydata_status == CONFIRMED
        if open_cancel:
            RetailCredit.objects.update(
                mydata_cancel_unanswered_at=timezone.now()
            )

        self._refused(
            aade,
            order,
            invoice,
            _cancel_first(f"credit document {credit.credit_number}")
            + ONLY_UNUSED,
        )

    def test_c2_every_one_is_named(self, aade):
        order, invoice = _refunded()
        RefundService.refund_order(order, amount=eur("20.00"))
        first, second = credits_of(order)

        self._refused(
            aade,
            order,
            invoice,
            _cancel_first(
                f"credit document {first.credit_number}, credit document "
                f"{second.credit_number}"
            )
            + ONLY_UNUSED,
        )

    @pytest.mark.parametrize(
        ("state", "asks"),
        [
            (
                {"mydata_status": MyDataStatus.SUBMITTED},
                "The platform asks again by itself: try again in a while.",
            ),
            (
                {
                    "mydata_status": MyDataStatus.REJECTED,
                    "mydata_error_code": "140",
                    "mydata_unanswered_since": timezone.now(),
                },
                "The platform asks again by itself: try again in a while.",
            ),
            (
                {
                    "mydata_status": MyDataStatus.REJECTED,
                    "mydata_error_code": "228",
                },
                (
                    "The platform cannot find out by itself: the order's "
                    "history says what to do."
                ),
            ),
        ],
        ids=["being sent", "an earlier send unanswered", "228 without a MARK"],
    )
    def test_c4_one_aade_may_hold(self, by_hand, state, asks):
        order, invoice = _refunded()
        create_pending_credits(order.pk)
        RetailCredit.objects.update(**state)
        credit = credits_of(order).get()

        self._refused(
            by_hand,
            order,
            invoice,
            "It is not known whether myDATA holds credit document "
            f"{credit.credit_number}, issued for the receipt. {asks}",
        )

    @pytest.mark.parametrize(
        "state",
        [
            {},
            {
                "mydata_status": MyDataStatus.REJECTED,
                "mydata_error_code": "140",
            },
        ],
        ids=["never sent", "refused"],
    )
    def test_c5_one_aade_never_had_is_withdrawn_with_it(
        self, by_hand, commit, state
    ):
        order, invoice = _refunded()
        create_pending_credits(order.pk)
        if state:
            RetailCredit.objects.update(**state)

        with commit():
            assert cancel_receipt_of(order) is True

        credit = credits_of(order).get()
        assert (credit.mydata_status, credit.mydata_error_code) == (
            CANCELED,
            "RECEIPT",
        )
        assert by_hand.credits == []
        assert by_hand.cancelled == [invoice.mydata_mark]

    def test_c5_a_return_receipt_it_refused_is_withdrawn_too(
        self,
        aade,
        returns_in_force,
        commit,
        django_capture_on_commit_callbacks,
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        receipt = ReturnReceipt.objects.create(
            order=order,
            invoice=invoice,
            return_number="RET-2027-000001",
            mydata_status=MyDataStatus.REJECTED,
            mydata_error_code="140",
        )

        with commit():
            assert cancel_receipt_of(order) is True

        receipt.refresh_from_db()
        assert receipt.mydata_status == CANCELED
        assert aade.returns == []

    def test_c2_a_return_receipt(
        self, aade, returns_in_force, django_capture_on_commit_callbacks
    ):
        order, invoice = _shipped_acs(django_capture_on_commit_callbacks)
        ReturnReceipt.objects.create(
            order=order,
            invoice=invoice,
            return_number="RET-2027-000001",
            mydata_status=CONFIRMED,
            mydata_mark=400000000001103,
        )

        self._refused(
            aade,
            order,
            invoice,
            _cancel_first("return receipt RET-2027-000001"),
        )

    def test_c2_the_receipt_of_a_canceled_order_stands_and_is_credited(
        self, aade, dispatch_point, commit, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        invoice = issue_receipt_of(order, django_capture_on_commit_callbacks)
        ReturnReceipt.objects.create(
            order=order,
            invoice=invoice,
            return_number="RET-2027-000001",
            mydata_status=CONFIRMED,
            mydata_mark=400000000001103,
        )
        Invoice.objects.update(cancel_requested_at=timezone.now())
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED,
            metadata={"cancellation": {"shipment_cancel": {"ok": True}}},
        )

        with commit():
            assert settle_canceled_receipt(order.pk) == "credited"

        assert aade.cancelled == []
        invoice.refresh_from_db()
        assert invoice.has_open_cancel() is False
        assert (
            f"Receipt {invoice.invoice_number} of the canceled order is not "
            "canceled in myDATA: another document of it is in force there "
            "(RET-2027-000001). A credit document is issued instead."
        ) in order_notes(order)

    def test_c6_i3_credit_then_receipt_then_a_receipt_for_the_rest(
        self, aade, mailoutbox
    ):
        order, invoice = _refunded()
        credit = credits_of(order).get()
        assert cancel_mydata_credit(credit.pk) is True

        assert cancel_receipt_of(order) is True

        assert aade.cancelled == [credit.mydata_mark, invoice.mydata_mark]
        assert order_notes(order)[0] == _left()
        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        mailoutbox.clear()

        assert _issue(order) == _scheduled(order)
        issue_pending_credits(order.pk)

        assert _receipts(order) == [
            (Decimal("100.00"), False, CANCELED),
            (Decimal("70.00"), True, CONFIRMED),
        ]
        # What went back is on the new receipt, and on nothing else.
        assert (len(aade.credits), aade.receipts[-1].gross) == (1, Decimal(70))
        new_invoice = _now(order).invoice
        assert new_invoice is not None
        assert [name for m in mailoutbox for name, *_ in m.attachments] == [
            f"{new_invoice.invoice_number}.pdf"
        ]

    def test_c1_what_is_left_is_said_once_aade_answers_too(self, aade):
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        aade.lose_cancel_answers = True
        with patch.object(cancel_mydata_invoice, "max_retries", 0):
            assert cancel_receipt_of(order) is False
        assert _left() not in order_notes(order)

        assert (
            decide_unanswered_cancel("order.invoice", invoice.pk) == "canceled"
        )

        assert order_notes(order)[0] == _left()

    def test_c1_i4_nothing_is_left_of_a_sale_paid_back_in_full(self, aade):
        order, _invoice = _refunded(None)
        assert cancel_mydata_credit(credits_of(order).get().pk) is True
        assert cancel_receipt_of(order) is True

        why = (
            "Order #%(order_id)s was refunded in full before its receipt was "
            "issued, so there is no sale to document."
        )
        assert order_notes(order)[0] == _none_follows(why, order)
        assert _issue(order) == why % {"order_id": order.pk}
        assert _receipts(order) == [(Decimal("100.00"), True, CANCELED)]


class TestAnotherReceipt:
    @pytest.fixture
    def canceled(self, aade) -> Order:
        """A sale of 100 whose receipt staff canceled in myDATA."""
        order = paid_receipt_order()
        registered_receipt_of(order)
        assert cancel_receipt_of(order) is True
        return _now(order)

    @pytest.mark.parametrize(
        "status",
        [OrderStatus.SHIPPED, OrderStatus.DELIVERED, OrderStatus.COMPLETED],
    )
    def test_i1_staff_issue_it(self, aade, canceled, status, mailoutbox):
        Order.objects.filter(pk=canceled.pk).update(status=status)
        old = canceled.invoice
        assert old is not None
        mailoutbox.clear()

        assert _issue(canceled) == _scheduled(canceled)

        assert _receipts(canceled) == [
            (Decimal("100.00"), False, CANCELED),
            (Decimal("100.00"), True, CONFIRMED),
        ]
        new = _now(canceled).invoice
        assert new is not None
        assert (new.issue_date, new.mydata_mark != old.mydata_mark) == (
            timezone.localdate(),
            True,
        )
        assert len(mailoutbox) == 1
        assert (
            order_notes(canceled).count(
                _noted(ASKED_FOR, receipt=old.invoice_number)
            )
            == 1
        )
        # I8: pressed again, it says what is there, and nothing follows.
        assert _issue(canceled) == (
            f"Order #{canceled.pk} has receipt {new.invoice_number} already, "
            "registered in myDATA."
        )
        assert len(_receipts(canceled)) == 2

    def test_i2_nothing_else_does(self, aade, canceled, caplog):
        Order.objects.filter(pk=canceled.pk).update(
            metadata={"receipt_deferred": True}
        )
        before = _receipts(canceled)

        with caplog.at_level("INFO", logger="order.tasks.receipts"):
            assert generate_order_invoice(canceled.pk) is False
        allocate_credit_sources()
        retry_receipts_with_mydata()

        assert (
            _receipts(canceled)
            == before
            == [(Decimal("100.00"), True, CANCELED)]
        )
        assert (
            f"No receipt issued for order #{canceled.pk}: The receipt of order "
            f"#{canceled.pk} was canceled in myDATA. Only you can issue "
            "another."
        ) in caplog.messages

    @pytest.mark.parametrize(
        "status", [OrderStatus.CANCELED, OrderStatus.REFUNDED]
    )
    def test_i5_none_for_an_order_that_is_over(self, aade, canceled, status):
        Order.objects.filter(pk=canceled.pk).update(status=status)
        canceled = _now(canceled)

        assert _issue(canceled) == (
            "A retail receipt is issued for a receipt order from shipment "
            "on, or before pickup with movement indication. "
            f"Order #{canceled.pk} is Receipt, status "
            f"{canceled.get_status_display()}."
        )
        assert _receipts(canceled) == [(Decimal("100.00"), True, CANCELED)]

    def test_i6_none_for_a_parcel_that_came_back_unpaid(self, aade):
        order = paid_receipt_order(paid_online=False)
        registered_receipt_of(order)
        OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
        assert cancel_mydata_credit(credits_of(order).get().pk) is True
        assert cancel_receipt_of(order) is True

        why = (
            "Order #%(order_id)s closed unpaid, so there is no sale to "
            "document."
        )
        assert order_notes(order)[0] == _none_follows(why, order)
        assert _issue(order) == why % {"order_id": order.pk}
        assert _receipts(order) == [(Decimal("100.00"), True, CANCELED)]

    def test_i7_none_while_a_credit_of_the_canceled_one_is_in_force(self, aade):
        """As a receipt canceled before #1507 may have left it: the new one
        would be issued without the money that the credit takes off."""
        order, invoice = _refunded()
        Invoice.objects.filter(pk=invoice.pk).update(mydata_status=CANCELED)
        credit = credits_of(order).get()

        assert _issue(order) == (
            _cancel_first(f"credit document {credit.credit_number}")
            + ONLY_UNUSED
        )
        assert _receipts(order) == [(Decimal("100.00"), True, CANCELED)]

        assert cancel_mydata_credit(credit.pk) is True
        assert _issue(order) == _scheduled(order)
        assert _receipts(order)[1:] == [(Decimal("70.00"), True, CONFIRMED)]

    def test_i9_none_while_a_cancel_is_open(self, aade):
        order = paid_receipt_order()
        invoice = registered_receipt_of(order)
        Invoice.objects.filter(pk=invoice.pk).update(
            mydata_cancel_unanswered_at=timezone.now()
        )

        assert _issue(order) == (
            f"It is not known whether myDATA canceled {invoice.invoice_number},"
            " so nothing else is done with it. The platform asks again by "
            "itself: try again in a while."
        )
        assert len(_receipts(order)) == 1

    def test_i10_one_that_is_not_registered_is_sent_again(self, aade):
        order = paid_receipt_order()
        mark_shipped(order)
        generate_invoice(order)
        assert _receipts(order) == [
            (Decimal("100.00"), True, MyDataStatus.NOT_SENT)
        ]

        assert _issue(order) == _scheduled(order)

        assert _receipts(order) == [(Decimal("100.00"), True, CONFIRMED)]

    def test_i11_one_that_waits_for_a_refund_does_follow(self, aade, canceled):
        """What the button says: “issued by itself once it is”."""
        with patch(
            "order.tasks.receipts.receipt_blockers",
            return_value="a refund",
        ):
            assert _issue(canceled) == (
                f"The receipt of order #{canceled.pk} is deferred: it waits "
                "for a refund to be settled, and is issued by itself once it "
                "is."
            )
        assert _receipts(canceled) == [(Decimal("100.00"), False, CANCELED)]
        assert not CreditAllocation.objects.filter(order=canceled).exists()

        allocate_credit_sources()

        assert _receipts(canceled)[1:] == [(Decimal("100.00"), True, CONFIRMED)]


def _left_unsaid(new: Invoice, left: datetime | None) -> str:
    """The note of *new*, issued after its parcel left; *left*, when that was
    in an earlier month."""
    said = [
        _noted("Receipt %(number)s:", number=new.invoice_number),
        _noted(
            "The movement of the goods stays without a document: none can be "
            "issued after it."
        ),
    ]
    if left is not None:
        with translation.override(store_language()):
            on = date_format(timezone.localtime(left))
        said.append(_noted(VAT, date=on))
    return " ".join(said)


@pytest.mark.usefixtures("dispatch_point")
class TestItsMovement:
    def _canceled(self, order: Order) -> None:
        assert cancel_receipt_of(order) is True

    def test_i12_before_the_pickup_it_declares_it(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        first = issue_receipt_of(order, django_capture_on_commit_callbacks)
        assert first.movement
        self._canceled(order)

        with commit():
            assert _issue(order) == _scheduled(order)

        new = _now(order).invoice
        assert new is not None
        assert new != first
        assert new.movement["dispatch_date"] == str(timezone.localdate())
        assert [sent.is_delivery_note for sent in aade.receipts] == [True, True]
        assert _noted(ASKED_FOR, receipt=first.invoice_number) in order_notes(
            order
        )

        # It leaves under it: nothing more is issued.
        with commit():
            OrderLifecycleService.update_order_status(
                _now(order), OrderStatus.SHIPPED
            )
        assert len(_receipts(order)) == 2

    @pytest.mark.parametrize("days_ago", [0, 40])
    def test_i13_after_it_left_it_declares_none(
        self, aade, commit, django_capture_on_commit_callbacks, days_ago
    ):
        order, first = _shipped_acs(django_capture_on_commit_callbacks)
        left = timezone.now() - timedelta(days=days_ago)
        if days_ago:
            Order.objects.filter(pk=order.pk).update(shipped_at=left)
        self._canceled(order)

        with commit():
            assert _issue(order) == _scheduled(order)

        new = _now(order).invoice
        assert new is not None
        assert (new.movement, new.mydata_status, new.is_deliverable()) == (
            {},
            CONFIRMED,
            True,
        )
        assert [sent.is_delivery_note for sent in aade.receipts] == [
            True,
            False,
        ]
        assert _noted(ASKED_FOR, receipt=first.invoice_number) in order_notes(
            order
        )
        assert _left_unsaid(new, left if days_ago else None) in order_notes(
            order
        )

    def test_i11_i13_what_it_leaves_unsaid_is_judged_when_it_is_issued(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        """At the press the parcel had not left."""
        order = acs_order()
        issue_receipt_of(order, django_capture_on_commit_callbacks)
        self._canceled(order)
        with patch(
            "order.tasks.receipts.receipt_blockers", return_value="a refund"
        ):
            assert "deferred" in _issue(order)
        with commit():
            OrderLifecycleService.update_order_status(
                _now(order), OrderStatus.SHIPPED
            )
        left = timezone.now() - timedelta(days=40)
        # As if the shipping had found it still waiting for its refund.
        Invoice.objects.in_force().filter(order=order).delete()
        Order.objects.filter(pk=order.pk).update(
            shipped_at=left, metadata={"receipt_deferred": True}
        )

        with commit():
            allocate_credit_sources()

        new = _now(order).invoice
        assert new is not None
        assert new.movement == {}
        assert _left_unsaid(new, left) in order_notes(order)

    def test_i2_shipping_does_not_bring_back_what_staff_canceled(
        self, aade, commit, django_capture_on_commit_callbacks
    ):
        order = acs_order()
        issue_receipt_of(order, django_capture_on_commit_callbacks)
        self._canceled(order)

        with commit():
            OrderLifecycleService.update_order_status(
                _now(order), OrderStatus.SHIPPED
            )

        assert [status for *_rest, status in _receipts(order)] == [CANCELED]


def test_an_unanswered_credit_is_registered_and_then_named(aade):
    """The platform asks by itself, as the refusal says."""
    order = paid_receipt_order()
    registered_receipt_of(order)
    with (
        patch(SEND, side_effect=MyDataTransportError("timeout")),
        patch.object(send_credit_to_mydata, "max_retries", 0),
    ):
        RefundService.refund_order(order, amount=eur("30.00"))
    credit = credits_of(order).get()
    assert "It is not known" in _press(order, "cancel_mydata_invoice_now")
    then = timezone.now() - timedelta(hours=1)
    RetailCredit.objects.update(
        updated_at=then, mydata_sent_at=then, mydata_send_deadline=then
    )

    assert retry_receipts_with_mydata() == 1

    assert credits_of(order).get().mydata_status == CONFIRMED
    assert _press(order, "cancel_mydata_invoice_now") == (
        _cancel_first(f"credit document {credit.credit_number}") + ONLY_UNUSED
    )
