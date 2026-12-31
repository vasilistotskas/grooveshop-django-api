"""What an order's books say when the provider captured a cent more or less than
its price, or the customer paid twice: the receipt, its credits, the entry
"beyond the receipt", the "paid too much" flag and the turnover, for each way
the money goes back (#1546)."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import NamedTuple

import pytest
import stripe
from django.utils import timezone

from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order, OrderItem, PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.reporting import turnover
from order.tasks.mydata import send_invoice_to_mydata
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import generate_order_invoice
from order.vat_snapshot import write_vat_lines
from tests.integration.order.credit_allocation.events import build_order
from tests.integration.order.credit_allocation.support import (
    ZERO,
    duplicate_payment,
    points_order,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
)
from tests.utils.orders import courier_cash_order
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

#: What was captured for an order of 100.00.
PAID = {
    "exact": ("100.00",),
    "over": ("100.01",),
    "short": ("99.99",),
    "twice": ("100.00", "100.00"),
}


class Books(NamedTuple):
    #: ``None``: the order has none.
    receipt: str | None
    credits: list[str]
    beyond: str = "0.00"
    turnover: str = "0.00"
    #: Staff are told to refund the excess.
    paid_too_much: bool = False


@pytest.fixture(autouse=True)
def stripe_refunds():
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as fake,
    ):
        yield fake


@pytest.fixture
def staff():
    return UserAccountFactory(is_staff=True, is_superuser=True)


def _order(paid: tuple[str, ...], order: Order | None = None) -> Order:
    order = order or paid_receipt_order()
    write_vat_lines(order)
    order.payment_transactions.update(amount=eur(paid[0]))
    for amount in paid[1:]:
        duplicate_payment(order, amount)
    return order


def _receipt(order: Order) -> None:
    Order.objects.filter(pk=order.pk).update(shipped_at=timezone.now())
    mark_shipped(order)
    generate_order_invoice(order.pk)
    if Invoice.objects.filter(order=order).exists():
        send_invoice_to_mydata(order.pk)


def _refund(order: Order, amount: str | None = None) -> None:
    order.refresh_from_db()
    RefundService.refund_order(order, amount=eur(amount) if amount else None)


def _dispute(order: Order, staff, *, returned: bool, last: int = 0) -> None:
    """The customer's bank takes back what is left of each payment (or of the
    *last* so many), and staff say whether the goods came back."""
    charges = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    ).order_by("pk")
    for charge in list(charges)[-last:]:
        left = PaymentLedger.left_on(charge)
        if left > 0:
            LedgerEntries.record_chargeback(
                order,
                charge=charge,
                amount=eur(str(left)),
                reference=f"dp_{charge.pk}",
            )
    decide_chargebacks(order.pk, goods_returned=returned, user=staff)


def _books(order: Order) -> Books:
    create_pending_credits(order.pk)
    order.refresh_from_db()
    receipt = Invoice.objects.filter(order=order).first()
    today = timezone.localdate()
    beyond = credit_blockers.beyond_receipt_orders().filter(order=order)
    return Books(
        receipt=str(receipt.total.amount) if receipt else None,
        credits=[str(credit.total.amount) for credit in credits_of(order)],
        beyond=str(sum((row.uncovered for row in beyond), Decimal("0.00"))),
        turnover=str(
            turnover.total(turnover.figures(today, today, None)).gross
        ),
        paid_too_much=order.overcharged_at is not None,
    )


WAYS: dict[str, Callable] = {
    "refund-receipt": lambda o, s: (_refund(o), _receipt(o)),
    "receipt-refund": lambda o, s: (_receipt(o), _refund(o)),
    "refund-40-rest-receipt": lambda o, s: (
        _refund(o, "40.00"),
        _refund(o),
        _receipt(o),
    ),
    "refund-40-receipt-rest": lambda o, s: (
        _refund(o, "40.00"),
        _receipt(o),
        _refund(o),
    ),
    "receipt-refund-40-rest": lambda o, s: (
        _receipt(o),
        _refund(o, "40.00"),
        _refund(o),
    ),
    "returned-receipt": lambda o, s: (
        _dispute(o, s, returned=True),
        _receipt(o),
    ),
    "receipt-returned": lambda o, s: (
        _receipt(o),
        _dispute(o, s, returned=True),
    ),
    "receipt-refund-40-returned": lambda o, s: (
        _receipt(o),
        _refund(o, "40.00"),
        _dispute(o, s, returned=True),
    ),
    "kept-receipt": lambda o, s: (_dispute(o, s, returned=False), _receipt(o)),
    "receipt-kept": lambda o, s: (_receipt(o), _dispute(o, s, returned=False)),
}

NOTHING = Books(None, [])
KEPT = Books("100.00", [], turnover="100.00")

#: The books of every payment and way. The turnover of a payment a cent short
#: keeps that cent: it counts the price sold and the money that went back.
TABLE = {
    "exact": {
        "refund-receipt": NOTHING,
        "receipt-refund": Books("100.00", ["100.00"]),
        "refund-40-rest-receipt": NOTHING,
        "refund-40-receipt-rest": Books("60.00", ["60.00"]),
        "receipt-refund-40-rest": Books("100.00", ["40.00", "60.00"]),
        "returned-receipt": NOTHING,
        "receipt-returned": Books("100.00", ["100.00"]),
        "receipt-refund-40-returned": Books("100.00", ["40.00", "60.00"]),
        "kept-receipt": KEPT,
        "receipt-kept": KEPT,
    },
    "over": {
        "refund-receipt": NOTHING,
        "receipt-refund": Books("100.00", ["100.00"]),
        "refund-40-rest-receipt": NOTHING,
        "refund-40-receipt-rest": Books("60.01", ["60.01"]),
        "receipt-refund-40-rest": Books("100.00", ["39.99", "60.01"]),
        "returned-receipt": NOTHING,
        "receipt-returned": Books("100.00", ["100.00"]),
        "receipt-refund-40-returned": Books("100.00", ["39.99", "60.01"]),
        "kept-receipt": KEPT,
        "receipt-kept": KEPT,
    },
    "short": {
        "refund-receipt": NOTHING._replace(turnover="0.01"),
        "receipt-refund": Books("100.00", ["99.99", "0.01"], turnover="0.01"),
        "refund-40-rest-receipt": NOTHING._replace(turnover="0.01"),
        "refund-40-receipt-rest": Books(
            "60.00", ["59.99", "0.01"], turnover="0.01"
        ),
        "receipt-refund-40-rest": Books(
            "100.00", ["40.00", "59.99", "0.01"], turnover="0.01"
        ),
        "returned-receipt": NOTHING._replace(turnover="0.01"),
        "receipt-returned": Books("100.00", ["99.99"], turnover="0.01"),
        "receipt-refund-40-returned": Books(
            "100.00", ["40.00", "59.99"], turnover="0.01"
        ),
        "kept-receipt": KEPT,
        "receipt-kept": KEPT,
    },
    "twice": {
        "refund-receipt": NOTHING,
        "receipt-refund": Books("100.00", ["100.00"]),
        "refund-40-rest-receipt": NOTHING,
        "refund-40-receipt-rest": Books("100.00", ["100.00"]),
        "receipt-refund-40-rest": Books("100.00", ["100.00"]),
        "returned-receipt": NOTHING,
        "receipt-returned": Books("100.00", ["100.00"]),
        "receipt-refund-40-returned": Books("100.00", ["60.00", "40.00"]),
        "kept-receipt": KEPT,
        "receipt-kept": KEPT,
    },
}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("paid", PAID)
def test_the_books_of_a_payment_that_goes_back(paid, way, staff):
    order = _order(PAID[paid])

    WAYS[way](order, staff)

    assert _books(order) == TABLE[paid][way]


class TestADisputeTakesTheSaleFirst:
    """And a refund the duplicate payment first, so of two payments, one lost
    in a dispute and one refunded, exactly the sale is credited."""

    @pytest.mark.parametrize("receipt_first", [True, False])
    def test_the_other_payment_is_still_the_duplicate(
        self, receipt_first, staff
    ):
        order = _order(PAID["twice"])
        if receipt_first:
            _receipt(order)
        _dispute(order, staff, returned=True, last=1)
        if not receipt_first:
            _receipt(order)

        credited = ["100.00"] if receipt_first else []
        receipt = "100.00" if receipt_first else None
        assert _books(order) == Books(receipt, credited, paid_too_much=True)

        _refund(order)
        assert _books(order) == Books(receipt, credited)

    def test_a_refund_that_fails_later_does_not_make_the_dispute_goods(
        self, staff
    ):
        """100.00 of goods refunded by their line, the other payment lost in a
        dispute; then the provider reports the refund failed and it is made
        again. The goods came back once, and are credited once."""
        order = _order(PAID["twice"])
        _receipt(order)
        order.refresh_from_db()
        [line] = order.items.all()
        RefundService.refund_order(
            order, lines=[(line, 1)], include_shipping=False
        )
        refund = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND
        )
        _dispute(order, staff, returned=True)
        assert refund.charge is not None
        RefundBooking.book_refund_reversal(
            order,
            charge=refund.charge,
            amount=eur("100.00"),
            reference=refund.provider_reference,
        )

        _refund(order)

        assert _books(order) == Books("100.00", ["100.00"])

    def test_nor_does_a_later_dispute_take_the_same_excess_again(self, staff):
        """The goods refunded by their line, and 60.00 of the other payment
        lost in a dispute: that took none of the sale. The refund fails, and
        disputes take all that is left. 100.00 of that is the sale."""
        order = _order(PAID["twice"])
        _receipt(order)
        order.refresh_from_db()
        [line] = order.items.all()
        RefundService.refund_order(
            order, lines=[(line, 1)], include_shipping=False
        )
        refund = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND
        )
        assert refund.charge is not None
        other = order.payment_transactions.exclude(pk=refund.charge.pk).get(
            kind=PaymentTransactionKind.CHARGE
        )
        LedgerEntries.record_chargeback(
            order, charge=other, amount=eur("60.00"), reference="dp_first"
        )
        decide_chargebacks(order.pk, goods_returned=True, user=staff)
        RefundBooking.book_refund_reversal(
            order,
            charge=refund.charge,
            amount=eur("100.00"),
            reference=refund.provider_reference,
        )

        _dispute(order, staff, returned=True)

        assert _books(order) == Books("100.00", ["100.00"])


def _the_provider_refunds(order: Order, amount: str = "100.00") -> None:
    """The provider reports a refund of the last payment that nobody claimed."""
    charge = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    ).latest("pk")
    RefundBooking.book_refund(
        order,
        charge=charge,
        amount=eur(amount),
        reference=f"re_{order.payment_transactions.count()}",
    )


def _the_bank_takes_it(order: Order) -> None:
    charge = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    ).latest("pk")
    LedgerEntries.record_chargeback(
        order, charge=charge, amount=charge.amount, reference="dp_late"
    )


def _staff_say_returned(order: Order, staff) -> None:
    decide_chargebacks(order.pk, goods_returned=True, user=staff)


#: What becomes of a payment of 100.00 that arrives after the order closed.
LATE: dict[str, tuple[Callable, str]] = {
    "refunded": (lambda o, s: _refund(o), "0.00"),
    "refunded-by-the-provider": (
        lambda o, s: _the_provider_refunds(o),
        "0.00",
    ),
    "disputed": (
        lambda o, s: (_the_bank_takes_it(o), _staff_say_returned(o, s)),
        "0.00",
    ),
    "disputed-refunded-decided": (
        lambda o, s: (
            _the_bank_takes_it(o),
            _the_provider_refunds(o),
            _staff_say_returned(o, s),
        ),
        "100.00",
    ),
    "disputed-decided-refunded": (
        lambda o, s: (
            _the_bank_takes_it(o),
            _staff_say_returned(o, s),
            _the_provider_refunds(o),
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
        _receipt(order)
        OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
        if request.param == "credited":
            assert _books(order) == Books("100.00", ["100.00"])
        self._pay(order)
        return order

    @staticmethod
    def _pay(order: Order, amount: str = "100.00") -> None:
        LedgerEntries.record_charge(
            order,
            amount=eur(amount),
            provider="stripe",
            reference=f"pi_late_{order.payment_transactions.count()}",
        )

    @pytest.mark.parametrize("way", LATE)
    def test_the_books_of_a_late_payment_that_goes_back(
        self, closed, way, staff
    ):
        goes_back, lost = LATE[way]
        goes_back(closed, staff)

        assert _books(closed) == Books("100.00", ["100.00"], beyond=lost)

    def test_money_after_a_loss_is_neither_owed_nor_lost_again(self, closed):
        """150.00 went out for 100.00. Then 50.00 comes in, which makes the
        loss good, and goes back too: 50.00 is lost, not 100.00."""
        _the_provider_refunds(closed, "150.00")
        assert _books(closed) == Books("100.00", ["100.00"], beyond="50.00")
        self._pay(closed, "50.00")
        assert _books(closed) == Books("100.00", ["100.00"], beyond="50.00")

        _the_provider_refunds(closed, "50.00")

        assert _books(closed) == Books("100.00", ["100.00"], beyond="50.00")


class TestMoneyThatCameBeforeTheOrderClosed:
    """60.00 captured for 100.00 pay nothing, so the parcel still comes back
    unpaid. What went back of them before is of the sale, and no loss."""

    @pytest.fixture
    def order(self):
        order = paid_receipt_order(paid_online=False)
        write_vat_lines(order)
        _receipt(order)
        TestAnOrderThatClosedUnpaid._pay(order, "60.00")
        return order

    @staticmethod
    def _comes_back(order: Order) -> None:
        order.refresh_from_db()
        OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
        order.refresh_from_db()
        assert order.closed_unpaid_at is not None

    def test_a_dispute_decided_before(self, order, staff):
        """The later 100.00 go back, and 60.00 more than there was."""
        _the_bank_takes_it(order)
        _staff_say_returned(order, staff)
        self._comes_back(order)
        TestAnOrderThatClosedUnpaid._pay(order)
        _the_provider_refunds(order)

        _the_provider_refunds(order, "60.00")

        assert _books(order) == Books(
            "100.00", ["60.00", "40.00"], beyond="60.00"
        )

    def test_a_refund_made_before_and_confirmed_after(
        self, order, stripe_refunds
    ):
        """30.00 of the 60.00, and then the provider refunds all 60.00."""
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        _refund(order, "30.00")
        stripe_refunds.fail_with = None
        self._comes_back(order)
        claim = RefundAttempt.objects.live().get(order=order)
        RefundBooking.book_share(
            order, claim, claim.amount, "re_1", claim.reason
        )

        _the_provider_refunds(order, "60.00")

        assert _books(order) == Books(
            "100.00", ["30.00", "70.00"], beyond="30.00"
        )


def test_a_dispute_that_waited_for_a_refund_takes_none_of_the_gift_card(
    stripe_refunds, staff
):
    """The bank took the 70.00 paid by card while their refund was in flight,
    and the refund went through: 70.00 are lost, and the 20.00 of the gift card
    are still on the receipt."""
    order = _order(("70.00",), points_order(gift="20.00"))
    _receipt(order)
    stripe_refunds.fail_with = stripe.APIConnectionError("x")
    _refund(order, "70.00")
    stripe_refunds.fail_with = None
    _the_bank_takes_it(order)
    _staff_say_returned(order, staff)
    assert credit_allocation.undecided(order)

    claim = RefundAttempt.objects.live().get(order=order)
    RefundBooking.book_share(order, claim, claim.amount, "re_1", claim.reason)
    allocate_credit_sources()

    assert _books(order) == Books(
        "90.00", ["70.00"], beyond="70.00", turnover="-50.00"
    )


class TestALossBesideAGiftCard:
    """A sale of 90.00: 50.00 by gift card and 40.00 by card. The receipt has
    room for the gift card's part, which nobody gave back, so the room says
    nothing of a loss."""

    @pytest.fixture
    def order(self):
        return _order(("40.00",), points_order(gift="50.00"))

    @staticmethod
    def _claimed(order: Order, stripe_refunds) -> RefundAttempt:
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        _refund(order, "40.00")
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
            _receipt(order)
        claim = self._claimed(order, stripe_refunds)
        if taken == "40.00":
            _the_bank_takes_it(order)
            _staff_say_returned(order, staff)
        else:
            _the_provider_refunds(order, taken)
        assert credit_allocation.undecided(order)
        assert credit_blockers.blocking_claims(order) == [claim]

        self._settled(order, claim)
        assert not credit_allocation.undecided(order)
        if not receipt_first:
            _receipt(order)

        lost = Decimal(taken)
        assert _books(order) == Books(
            "90.00" if receipt_first else "50.00",
            ["40.00"] if receipt_first else [],
            beyond=taken,
            turnover=str(Decimal("50.00") - lost),
        )

    def test_a_claim_in_flight_that_is_declined(
        self, order, stripe_refunds, staff
    ):
        """The wait ends there too: the dispute is the only one that took."""
        _receipt(order)
        claim = self._claimed(order, stripe_refunds)
        _the_bank_takes_it(order)
        _staff_say_returned(order, staff)

        refund_reconciliation._decline(claim, "declined")
        allocate_credit_sources()

        assert not credit_allocation.undecided(order)
        assert _books(order) == Books("90.00", ["40.00"], turnover="50.00")

    def test_a_refund_staff_make_after_a_loss(self, order, staff):
        """The first 40.00 went back twice, by the bank and by the provider,
        so the second 40.00 are the store's: the gift card's part of the
        receipt would have had room for their credit."""
        _receipt(order)
        _the_bank_takes_it(order)
        _staff_say_returned(order, staff)
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        TestAnOrderThatClosedUnpaid._pay(order, "40.00")
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("40.00"), reference="re_first"
        )

        _staff_refund_is_refused(order, "40.00", left="0.00")

        assert _books(order) == Books("90.00", ["40.00"], turnover="50.00")


def test_lines_paid_with_a_second_payment_hide_no_loss():
    """A sale of 100.00: 80.00 by gift card, 20.00 by card, and the 20.00 paid
    twice. The line of 60.00 goes back as both payments and 20.00 onto the gift
    card, which is no loss; the 20.00 the provider refunds once more is."""
    order = _order(
        ("20.00", "20.00"),
        build_order(
            [("24", "60.00", 1), ("13", "40.00", 1)],
            ZERO,
            Decimal("80.00"),
            ZERO,
        ),
    )
    _receipt(order)
    order.refresh_from_db()
    RefundService.refund_order(
        order,
        lines=[(order.items.get(price=eur("60.00")), 1)],
        include_shipping=False,
    )
    assert _books(order).beyond == "0.00"

    _the_provider_refunds(order, "20.00")

    books = _books(order)
    assert sum(map(Decimal, books.credits)) == Decimal("60.00")
    assert books._replace(credits=[]) == Books(
        "100.00", [], beyond="20.00", turnover="20.00"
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
    order = _order(
        PAID["twice"],
        paid_receipt_order(lines=(("24", "60.00"), ("13", "40.00"))),
    )
    _receipt(order)
    stripe_refunds.fail_with = stripe.APIConnectionError("x")
    _refund(order, "100.00")
    stripe_refunds.fail_with = None

    _ask(order, "40.00", order.items.get(price=eur("40.00")))

    assert PaymentLedger.refunded(order) == Decimal("40.00")
    assert _books(order).credits == ["40.00"]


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
        _receipt(order)
        if request.param != "paid":
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )
            if request.param == "closed-and-credited":
                create_pending_credits(order.pk)
            TestAnOrderThatClosedUnpaid._pay(order)
        _the_bank_takes_it(order)
        _staff_say_returned(order, staff)
        TestAnOrderThatClosedUnpaid._pay(order)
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

        books = _books(order)
        assert (books.beyond, books.paid_too_much) == ("0.00", False)
        assert sum(map(Decimal, books.credits)) == Decimal("100.00")

    def test_by_line(self, order):
        self._the_provider_refunds_the_first(order, "100.00")
        line = order.items.get(price=eur("40.00"))

        _staff_refund_is_refused(order, "40.00", left="0.00", line=line)

        books = _books(order)
        assert (books.beyond, books.paid_too_much) == ("0.00", False)
        assert sum(map(Decimal, books.credits)) == Decimal("100.00")

    def test_what_can_still_go_back_does(self, order):
        """70.00 of the first were refunded, so 30.00 are owed back."""
        self._the_provider_refunds_the_first(order, "70.00")

        _staff_refund_is_refused(order, "100.00", left="30.00")
        _refund(order, "30.00")

        books = _books(order)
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
        _refund(order, "40.00")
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
        order = _order(
            PAID["twice"],
            paid_receipt_order(lines=(("24", "60.00"), ("13", "40.00"))),
        )
        _receipt(order)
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

        _refund(order, "30.01")

        assert PaymentLedger.refunded(order) == Decimal("100.00")

    @pytest.mark.parametrize("by_line", [False, True])
    def test_it_waits_for_a_claim_that_decides_it(
        self, order, stripe_refunds, by_line
    ):
        """20.00 of the 50.00 left are claimed without an answer."""
        self._the_provider_refunds_the_first(order, "50.00")
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        _refund(order, "20.00")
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


def test_a_loss_does_not_take_the_gift_cards_part_of_the_receipt():
    """The 70.00 paid by card go back twice. The receipt still has room for
    20.00, which the gift card paid and nobody gave back."""
    order = _order(("70.00",), points_order(gift="20.00"))
    _receipt(order)
    _the_provider_refunds(order, "70.00")

    _the_provider_refunds(order, "70.00")

    assert _books(order) == Books(
        "90.00", ["70.00"], beyond="70.00", turnover="-50.00"
    )


class TestADisputeWithARefundInFlight:
    """A refund by lines takes none of the cent. Until it is settled or
    declined nobody knows whether the dispute took it."""

    @pytest.fixture
    def order(self, stripe_refunds, staff):
        order = _order(
            PAID["over"],
            paid_receipt_order(lines=(("24", "60.00"), ("24", "40.00"))),
        )
        _receipt(order)
        order.refresh_from_db()
        line = order.items.get(price=eur("60.00"))
        stripe_refunds.fail_with = stripe.APIConnectionError("x")
        RefundService.refund_order(
            order, lines=[(line, 1)], include_shipping=False
        )
        stripe_refunds.fail_with = None
        [charge] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )
        LedgerEntries.record_chargeback(
            order, charge=charge, amount=eur("40.01"), reference="dp_1"
        )
        decide_chargebacks(order.pk, goods_returned=True, user=staff)
        return order

    def test_it_waits_for_the_claim(self, order):
        assert credit_allocation.undecided(order)
        assert credit_blockers.blocking_claims(order) == [
            RefundAttempt.objects.live().get(order=order)
        ]

    def test_the_claim_is_settled(self, order):
        claim = RefundAttempt.objects.live().get(order=order)
        RefundBooking.book_share(
            order, claim, claim.amount, "re_1", claim.reason
        )
        allocate_credit_sources()

        assert _books(order) == Books("100.00", ["60.00", "40.00"])

    def test_the_claim_is_declined(self, order):
        claim = RefundAttempt.objects.live().get(order=order)
        refund_reconciliation._decline(claim, "declined")
        allocate_credit_sources()
        _refund(order)

        assert _books(order) == Books("100.00", ["59.99", "40.01"])


def test_a_refund_in_flight_that_took_the_cent_leaves_none_for_the_dispute(
    stripe_refunds, staff
):
    """A refund of an amount takes the cent when it is made. The dispute of the
    rest is all goods, and is decided at once: the refund changes nothing."""
    order = _order(PAID["over"])
    _receipt(order)
    stripe_refunds.fail_with = stripe.APIConnectionError("x")
    _refund(order, "60.00")
    stripe_refunds.fail_with = None
    [charge] = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    )
    LedgerEntries.record_chargeback(
        order, charge=charge, amount=eur("40.01"), reference="dp_1"
    )
    decide_chargebacks(order.pk, goods_returned=True, user=staff)
    assert not credit_allocation.undecided(order)

    claim = RefundAttempt.objects.live().get(order=order)
    RefundBooking.book_share(order, claim, claim.amount, "re_1", claim.reason)

    assert _books(order) == Books("100.00", ["59.99", "40.01"])


@pytest.mark.parametrize(
    "paid", [("70.01",), ("70.00", "70.00")], ids=["over", "twice"]
)
def test_a_dispute_leaves_the_gift_cards_part_of_the_receipt(paid, staff):
    """20.00 by gift card, and more by card than the 70.00 left. The receipt
    has room for some of it, so the credit of the dispute took it from what
    the gift card paid."""
    order = _order(paid, points_order(gift="20.00"))
    _receipt(order)

    _dispute(order, staff, returned=True)

    assert _books(order) == Books("90.00", ["70.00"], turnover="20.00")


class TestWhatIsKeptOwesAReceipt:
    """Only the cent that a payment may fall short by, and still settle the
    order, is not kept. A payment that fell shorter is a part of the price."""

    def test_a_part_payment_given_back(self):
        order = _order(("60.00",))
        _refund(order)
        _receipt(order)

        assert _books(order) == Books("40.00", ["40.00"], turnover="40.00")

    def test_a_part_payment_given_back_and_the_order_now_paid_on_delivery(self):
        """60.00 captured of 100.00 and refunded, then staff switched it to
        cash on delivery: the parcel leaves with its price owed."""
        order = _order(("60.00",))
        _refund(order)
        Order.objects.filter(pk=order.pk).update(
            pay_way=courier_cash_order().pay_way
        )
        order.refresh_from_db()
        _receipt(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("40.00")

    def test_a_cent_the_store_keeps(self):
        order = _order(PAID["exact"])
        _refund(order, "99.99")
        _receipt(order)

        assert _books(order) == Books("0.01", [], turnover="0.01")

    def test_a_part_kept_of_a_payment_a_cent_short(self):
        order = _order(PAID["short"])
        _refund(order, "40.00")
        _receipt(order)

        assert _books(order) == Books("60.00", [], turnover="60.00")

    def test_a_dispute_whose_goods_were_kept(self, staff):
        """All the money of a payment a cent short went back, and 59.99 of it
        without the goods."""
        order = _order(PAID["short"])
        _refund(order, "40.00")
        _dispute(order, staff, returned=False)
        _receipt(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("60.00")

    def test_a_parcel_paid_on_delivery_whose_gift_card_went_back(self):
        """And its 10.00 of points. Nothing is captured yet, but the customer
        still owes the 70.00 left."""
        order = _order(PAID["exact"], points_order(gift="20.00"))
        PaymentTransaction.objects.filter(order=order).delete()
        Order.objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.PENDING, payment_id=""
        )
        order.refresh_from_db()
        RefundService.refund_order(order, amount=eur("30.00"))
        assert PaymentLedger.captured(order) == ZERO

        _receipt(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("70.00")
