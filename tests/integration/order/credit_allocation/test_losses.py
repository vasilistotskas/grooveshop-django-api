"""More paid out than came in: the store's loss is shown once, takes no credit that is
another's, and staff cannot add to it (#1546)."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest
import stripe

from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models import Order, OrderItem, PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.tasks.periodic import allocate_credit_sources
from order.vat_snapshot import write_vat_lines
from tests.integration.order.credit_allocation.books import (
    PAID,
    Books,
    books_of,
    issue_receipt,
    pay,
    sold,
    staff_refund,
    staff_say_returned,
    the_bank_takes_it,
    the_provider_refunds,
)
from tests.integration.order.credit_allocation.events import build_order
from tests.integration.order.credit_allocation.support import (
    ZERO,
    points_order,
)
from tests.utils.mydata_lifecycle import (
    eur,
    paid_receipt_order,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("stripe_refunds"),
]


#: What becomes of a payment of 100.00 that arrives after the order closed.
LATE: dict[str, tuple[Callable, str]] = {
    "refunded": (lambda o, s: staff_refund(o), "0.00"),
    "refunded-by-the-provider": (
        lambda o, s: the_provider_refunds(o),
        "0.00",
    ),
    "disputed": (
        lambda o, s: (the_bank_takes_it(o), staff_say_returned(o, s)),
        "0.00",
    ),
    "disputed-refunded-decided": (
        lambda o, s: (
            the_bank_takes_it(o),
            the_provider_refunds(o),
            staff_say_returned(o, s),
        ),
        "100.00",
    ),
    "disputed-decided-refunded": (
        lambda o, s: (
            the_bank_takes_it(o),
            staff_say_returned(o, s),
            the_provider_refunds(o),
        ),
        "100.00",
    ),
}


class TestAnOrderThatClosedUnpaid:
    """It is for nothing from then on: its close credits the receipt, once, and
    what is paid out beyond what came in is the store's loss, shown once."""

    @pytest.fixture(params=["credited", "not-credited-yet"])
    def closed(self, request):
        order = paid_receipt_order(paid_online=False)
        write_vat_lines(order)
        issue_receipt(order)
        OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
        if request.param == "credited":
            assert books_of(order) == Books("100.00", ["100.00"])
        pay(order)
        return order

    @pytest.mark.parametrize("way", LATE)
    def test_the_books_of_a_late_payment_that_goes_back(
        self, closed, way, staff
    ):
        goes_back, lost = LATE[way]
        goes_back(closed, staff)

        assert books_of(closed) == Books("100.00", ["100.00"], beyond=lost)

    def test_money_after_a_loss_is_neither_owed_nor_lost_again(self, closed):
        """150.00 went out for 100.00. Then 50.00 comes in, which makes the
        loss good, and goes back too: 50.00 is lost, not 100.00."""
        the_provider_refunds(closed, "150.00")
        assert books_of(closed) == Books("100.00", ["100.00"], beyond="50.00")
        pay(closed, "50.00")
        assert books_of(closed) == Books("100.00", ["100.00"], beyond="50.00")

        the_provider_refunds(closed, "50.00")

        assert books_of(closed) == Books("100.00", ["100.00"], beyond="50.00")


class TestMoneyThatCameBeforeTheOrderClosed:
    """60.00 captured for 100.00 pay nothing, so the parcel still comes back
    unpaid. What went back of them before is of the sale, and no loss."""

    @pytest.fixture
    def order(self):
        order = paid_receipt_order(paid_online=False)
        write_vat_lines(order)
        issue_receipt(order)
        pay(order, "60.00")
        return order

    @staticmethod
    def _comes_back(order: Order) -> None:
        order.refresh_from_db()
        OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
        order.refresh_from_db()
        assert order.closed_unpaid_at is not None

    def test_a_dispute_decided_before(self, order, staff):
        """The later 100.00 go back, and 60.00 more than there was."""
        the_bank_takes_it(order)
        staff_say_returned(order, staff)
        self._comes_back(order)
        pay(order)
        the_provider_refunds(order)

        the_provider_refunds(order, "60.00")

        assert books_of(order) == Books(
            "100.00", ["60.00", "40.00"], beyond="60.00"
        )

    def test_a_refund_made_before_and_confirmed_after(
        self, order, stripe_refunds
    ):
        """30.00 of the 60.00, and then the provider refunds all 60.00."""
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        staff_refund(order, "30.00")
        stripe_refunds.fail_with = None
        self._comes_back(order)
        claim = RefundAttempt.objects.live().get(order=order)
        RefundBooking.book_share(
            order, claim, claim.amount, "re_1", claim.reason
        )

        the_provider_refunds(order, "60.00")

        assert books_of(order) == Books(
            "100.00", ["30.00", "70.00"], beyond="30.00"
        )


def test_a_dispute_that_waited_for_a_refund_takes_none_of_the_gift_card(
    stripe_refunds, staff
):
    """The bank took the 70.00 paid by card while their refund was in flight,
    and the refund went through: 70.00 are lost, and the 20.00 of the gift card
    are still on the receipt."""
    order = sold(("70.00",), points_order(gift="20.00"))
    issue_receipt(order)
    stripe_refunds.fail_with = stripe.APIConnectionError("x")
    staff_refund(order, "70.00")
    stripe_refunds.fail_with = None
    the_bank_takes_it(order)
    staff_say_returned(order, staff)
    assert credit_allocation.undecided(order)

    claim = RefundAttempt.objects.live().get(order=order)
    RefundBooking.book_share(order, claim, claim.amount, "re_1", claim.reason)
    allocate_credit_sources()

    assert books_of(order) == Books(
        "90.00", ["70.00"], beyond="70.00", turnover="-50.00"
    )


class TestALossBesideAGiftCard:
    """A sale of 90.00: 50.00 by gift card and 40.00 by card. The receipt has
    room for the gift card's part, which nobody gave back, so the room says
    nothing of a loss."""

    @pytest.fixture
    def order(self):
        return sold(("40.00",), points_order(gift="50.00"))

    @staticmethod
    def _claimed(order: Order, stripe_refunds) -> RefundAttempt:
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        staff_refund(order, "40.00")
        stripe_refunds.fail_with = None
        return RefundAttempt.objects.live().get(order=order)

    @staticmethod
    def _settled(order: Order, claim: RefundAttempt) -> None:
        RefundBooking.book_share(
            order, claim, claim.amount, "re_claim", claim.reason
        )
        allocate_credit_sources()

    @pytest.mark.parametrize("receipt_first", [True, False])
    @pytest.mark.parametrize("taken", ["40.00", "39.00"])
    def test_a_claim_in_flight_when_more_is_taken(
        self, order, stripe_refunds, staff, receipt_first, taken
    ):
        """40.00 by the bank, or 39.00 by a refund the provider reports. It
        waits for the claim, and is the loss once that is settled."""
        if receipt_first:
            issue_receipt(order)
        claim = self._claimed(order, stripe_refunds)
        if taken == "40.00":
            the_bank_takes_it(order)
            staff_say_returned(order, staff)
        else:
            the_provider_refunds(order, taken)
        assert credit_allocation.undecided(order)
        assert credit_blockers.blocking_claims(order) == [claim]

        self._settled(order, claim)
        assert not credit_allocation.undecided(order)
        if not receipt_first:
            issue_receipt(order)

        lost = Decimal(taken)
        assert books_of(order) == Books(
            "90.00" if receipt_first else "50.00",
            ["40.00"] if receipt_first else [],
            beyond=taken,
            turnover=str(Decimal("50.00") - lost),
        )

    def test_a_claim_in_flight_that_is_declined(
        self, order, stripe_refunds, staff
    ):
        """The wait ends there too: the dispute is the only one that took."""
        issue_receipt(order)
        claim = self._claimed(order, stripe_refunds)
        the_bank_takes_it(order)
        staff_say_returned(order, staff)

        refund_reconciliation._decline(claim, "declined")
        allocate_credit_sources()

        assert not credit_allocation.undecided(order)
        assert books_of(order) == Books("90.00", ["40.00"], turnover="50.00")

    def test_a_refund_staff_make_after_a_loss(self, order, staff):
        """The first 40.00 went back twice, by the bank and by the provider,
        so the second 40.00 are the store's: the gift card's part of the
        receipt would have had room for their credit."""
        issue_receipt(order)
        the_bank_takes_it(order)
        staff_say_returned(order, staff)
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        pay(order, "40.00")
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("40.00"), reference="re_first"
        )

        _staff_refund_is_refused(order, "40.00", left="0.00")

        assert books_of(order) == Books("90.00", ["40.00"], turnover="50.00")


def test_lines_paid_with_a_second_payment_hide_no_loss():
    """A sale of 100.00: 80.00 by gift card, 20.00 by card, and the 20.00 paid
    twice. The line of 60.00 goes back as both payments and 20.00 onto the gift
    card, which is no loss; the 20.00 the provider refunds once more is."""
    order = sold(
        ("20.00", "20.00"),
        build_order(
            [("24", "60.00", 1), ("13", "40.00", 1)],
            ZERO,
            Decimal("80.00"),
            ZERO,
        ),
    )
    issue_receipt(order)
    order.refresh_from_db()
    RefundService.refund_order(
        order,
        lines=[(order.items.get(price=eur("60.00")), 1)],
        include_shipping=False,
    )
    assert books_of(order).beyond == "0.00"

    the_provider_refunds(order, "20.00")

    books = books_of(order)
    assert sum(map(Decimal, books.credits)) == Decimal("60.00")
    assert books._replace(credits=[]) == Books(
        "100.00", [], beyond="20.00", turnover="20.00"
    )


def test_a_loss_does_not_take_the_gift_cards_part_of_the_receipt():
    """The 70.00 paid by card go back twice. The receipt still has room for
    20.00, which the gift card paid and nobody gave back."""
    order = sold(("70.00",), points_order(gift="20.00"))
    issue_receipt(order)
    the_provider_refunds(order, "70.00")

    the_provider_refunds(order, "70.00")

    assert books_of(order) == Books(
        "90.00", ["70.00"], beyond="70.00", turnover="-50.00"
    )


def _ask(order: Order, amount: str, line: OrderItem | None) -> None:
    """Staff refund *amount*: of the *line* that is worth it, or as it is."""
    order.refresh_from_db()
    if line is None:
        RefundService.refund_order(order, amount=eur(amount))
    else:
        RefundService.refund_order(
            order, lines=[(line, 1)], include_shipping=False
        )


def _staff_refund_is_refused(
    order: Order, amount: str, *, left: str, line: OrderItem | None = None
) -> None:
    """Before the provider is asked, and with nothing claimed."""
    order.refresh_from_db()
    claims = RefundAttempt.objects.filter(order=order).count()
    refunded = PaymentLedger.refunded(order)
    with pytest.raises(PaymentError) as refused:
        _ask(order, amount, line)
    assert str(refused.value) == (
        "The rest of what was paid for this order has gone back already, so a "
        f"refund of €{amount} would pay out more than came in, and nothing was "
        f"refunded. Up to €{left} can still be refunded."
    )
    assert RefundAttempt.objects.filter(order=order).count() == claims
    assert PaymentLedger.refunded(order) == refunded


def test_lines_do_not_wait_for_a_claim_of_the_second_payment(stripe_refunds):
    """Lines are goods whichever way that claim ends, and no loss."""
    order = sold(
        PAID["twice"],
        paid_receipt_order(lines=(("24", "60.00"), ("13", "40.00"))),
    )
    issue_receipt(order)
    stripe_refunds.fail_with = stripe.APIConnectionError("x")
    staff_refund(order, "100.00")
    stripe_refunds.fail_with = None

    _ask(order, "40.00", order.items.get(price=eur("40.00")))

    assert PaymentLedger.refunded(order) == Decimal("40.00")
    assert books_of(order).credits == ["40.00"]


class TestARefundOfStaffThatWouldBeALoss:
    """A payment of 100.00 is lost in a dispute and returned, 100.00 more
    arrive, and the provider refunds the first as well: 200.00 in, 200.00 out.
    The second is the store's, though the provider still holds it."""

    LINES = (("24", "60.00"), ("13", "40.00"))

    @pytest.fixture(params=["paid", "closed", "closed-and-credited"])
    def order(self, request, staff):
        order = paid_receipt_order(
            lines=self.LINES, paid_online=request.param == "paid"
        )
        write_vat_lines(order)
        issue_receipt(order)
        if request.param != "paid":
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )
            if request.param == "closed-and-credited":
                create_pending_credits(order.pk)
            pay(order)
        the_bank_takes_it(order)
        staff_say_returned(order, staff)
        pay(order)
        return order

    @staticmethod
    def _the_provider_refunds_the_first(order: Order, amount: str) -> None:
        first = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        ).earliest("pk")
        RefundBooking.book_refund(
            order, charge=first, amount=eur(amount), reference="re_first"
        )

    def test_by_amount(self, order):
        self._the_provider_refunds_the_first(order, "100.00")

        _staff_refund_is_refused(order, "100.00", left="0.00")

        books = books_of(order)
        assert (books.beyond, books.paid_too_much) == ("0.00", False)
        assert sum(map(Decimal, books.credits)) == Decimal("100.00")

    def test_by_line(self, order):
        self._the_provider_refunds_the_first(order, "100.00")
        line = order.items.get(price=eur("40.00"))

        _staff_refund_is_refused(order, "40.00", left="0.00", line=line)

        books = books_of(order)
        assert (books.beyond, books.paid_too_much) == ("0.00", False)
        assert sum(map(Decimal, books.credits)) == Decimal("100.00")

    def test_what_can_still_go_back_does(self, order):
        """70.00 of the first were refunded, so 30.00 are owed back."""
        self._the_provider_refunds_the_first(order, "70.00")

        _staff_refund_is_refused(order, "100.00", left="30.00")
        staff_refund(order, "30.00")

        books = books_of(order)
        assert (books.beyond, books.paid_too_much) == ("0.00", False)
        assert sum(map(Decimal, books.credits)) == Decimal("100.00")

    @pytest.mark.parametrize("by_line", [False, True])
    def test_it_waits_for_a_claim_that_decides_it(
        self, order, stripe_refunds, by_line
    ):
        """40.00 of the 70.00 still owed back are claimed without an answer, so
        nobody knows whether more than 30.00 besides would be a loss."""
        self._the_provider_refunds_the_first(order, "30.00")
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        staff_refund(order, "40.00")
        stripe_refunds.fail_with = None
        amount = "40.00" if by_line else "35.00"
        line = order.items.get(price=eur(amount)) if by_line else None

        with pytest.raises(PaymentError, match="is waiting for the payment"):
            _ask(order, amount, line)

        claim = RefundAttempt.objects.live().get(order=order)
        RefundBooking.book_share(
            order, claim, claim.amount, "re_claim", claim.reason
        )
        _staff_refund_is_refused(order, amount, left="30.00", line=line)


class TestARefundOfStaffBesideKeptGoods:
    """Paid twice. The first payment is lost in a dispute whose goods the
    customer kept, so the sale stands, and the provider refunds that payment
    too: the order is still for goods, and the receipt has room, but 200.00 of
    200.00 are gone."""

    @pytest.fixture
    def order(self, staff):
        order = sold(
            PAID["twice"],
            paid_receipt_order(lines=(("24", "60.00"), ("13", "40.00"))),
        )
        issue_receipt(order)
        LedgerEntries.record_chargeback(
            order,
            charge=self._first(order),
            amount=eur("100.00"),
            reference="dp_first",
        )
        decide_chargebacks(order.pk, goods_returned=False, user=staff)
        return order

    @staticmethod
    def _first(order: Order) -> PaymentTransaction:
        return order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        ).earliest("pk")

    def _the_provider_refunds_the_first(self, order: Order, amount: str):
        RefundBooking.book_refund(
            order,
            charge=self._first(order),
            amount=eur(amount),
            reference="re_first",
        )

    @pytest.mark.parametrize("by_line", [False, True])
    def test_nothing_is_left(self, order, by_line):
        self._the_provider_refunds_the_first(order, "100.00")
        amount = "40.00" if by_line else "100.00"
        line = order.items.get(price=eur(amount)) if by_line else None

        _staff_refund_is_refused(order, amount, left="0.00", line=line)

    def test_to_the_last_cent(self, order):
        """69.99 of the first went back, so 30.01 are left of all of it."""
        self._the_provider_refunds_the_first(order, "69.99")
        _staff_refund_is_refused(order, "30.02", left="30.01")
        _staff_refund_is_refused(
            order,
            "40.00",
            left="30.01",
            line=order.items.get(price=eur("40.00")),
        )

        staff_refund(order, "30.01")

        assert PaymentLedger.refunded(order) == Decimal("100.00")

    @pytest.mark.parametrize("by_line", [False, True])
    def test_it_waits_for_a_claim_that_decides_it(
        self, order, stripe_refunds, by_line
    ):
        """20.00 of the 50.00 left are claimed without an answer."""
        self._the_provider_refunds_the_first(order, "50.00")
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        staff_refund(order, "20.00")
        stripe_refunds.fail_with = None
        amount = "40.00" if by_line else "35.00"
        line = order.items.get(price=eur(amount)) if by_line else None

        with pytest.raises(PaymentError, match="is waiting for the payment"):
            _ask(order, amount, line)

        claim = RefundAttempt.objects.live().get(order=order)
        refund_reconciliation._decline(claim, "declined")
        _ask(order, amount, line)
        assert PaymentLedger.refunded(order) == Decimal("50.00") + Decimal(
            amount
        )
