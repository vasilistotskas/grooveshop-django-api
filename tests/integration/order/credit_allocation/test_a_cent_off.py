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
from order.enum.status import PaymentStatus
from order.models import Invoice, Order, PaymentTransaction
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
    """No amount is small: only what nobody paid is not kept."""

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
