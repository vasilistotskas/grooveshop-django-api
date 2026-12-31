"""What an order's books say when the provider captured a cent more or less than
its price, or the customer paid twice: the receipt, its credits, the entry
"beyond the receipt", the "paid too much" flag and the turnover, for each way
the money goes back (#1546)."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

import pytest
import stripe

from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import blockers as credit_blockers
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import PaymentStatus
from order.models import Invoice, Order, PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.tasks.periodic import allocate_credit_sources
from tests.integration.order.credit_allocation.books import (
    PAID,
    Books,
    books_of,
    dispute,
    issue_receipt,
    sold,
    staff_refund,
)
from tests.integration.order.credit_allocation.support import (
    ZERO,
    points_order,
)
from tests.utils.mydata_lifecycle import (
    eur,
    paid_receipt_order,
)
from tests.utils.orders import courier_cash_order

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
    pytest.mark.usefixtures("stripe_refunds"),
]


WAYS: dict[str, Callable] = {
    "refund-receipt": lambda o, s: (staff_refund(o), issue_receipt(o)),
    "receipt-refund": lambda o, s: (issue_receipt(o), staff_refund(o)),
    "refund-40-rest-receipt": lambda o, s: (
        staff_refund(o, "40.00"),
        staff_refund(o),
        issue_receipt(o),
    ),
    "refund-40-receipt-rest": lambda o, s: (
        staff_refund(o, "40.00"),
        issue_receipt(o),
        staff_refund(o),
    ),
    "receipt-refund-40-rest": lambda o, s: (
        issue_receipt(o),
        staff_refund(o, "40.00"),
        staff_refund(o),
    ),
    "returned-receipt": lambda o, s: (
        dispute(o, s, returned=True),
        issue_receipt(o),
    ),
    "receipt-returned": lambda o, s: (
        issue_receipt(o),
        dispute(o, s, returned=True),
    ),
    "receipt-refund-40-returned": lambda o, s: (
        issue_receipt(o),
        staff_refund(o, "40.00"),
        dispute(o, s, returned=True),
    ),
    "kept-receipt": lambda o, s: (
        dispute(o, s, returned=False),
        issue_receipt(o),
    ),
    "receipt-kept": lambda o, s: (
        issue_receipt(o),
        dispute(o, s, returned=False),
    ),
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
    order = sold(PAID[paid])

    WAYS[way](order, staff)

    assert books_of(order) == TABLE[paid][way]


class TestADisputeTakesTheSaleFirst:
    """And a refund the duplicate payment first, so of two payments, one lost
    in a dispute and one refunded, exactly the sale is credited."""

    @pytest.mark.parametrize("receipt_first", [True, False])
    def test_the_other_payment_is_still_the_duplicate(
        self, receipt_first, staff
    ):
        order = sold(PAID["twice"])
        if receipt_first:
            issue_receipt(order)
        dispute(order, staff, returned=True, last=1)
        if not receipt_first:
            issue_receipt(order)

        credited = ["100.00"] if receipt_first else []
        receipt = "100.00" if receipt_first else None
        assert books_of(order) == Books(receipt, credited, paid_too_much=True)

        staff_refund(order)
        assert books_of(order) == Books(receipt, credited)

    def test_a_refund_that_fails_later_does_not_make_the_dispute_goods(
        self, staff
    ):
        """100.00 of goods refunded by their line, the other payment lost in a
        dispute; then the provider reports the refund failed and it is made
        again. The goods came back once, and are credited once."""
        order = sold(PAID["twice"])
        issue_receipt(order)
        order.refresh_from_db()
        [line] = order.items.all()
        RefundService.refund_order(
            order, lines=[(line, 1)], include_shipping=False
        )
        refund = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND
        )
        dispute(order, staff, returned=True)
        assert refund.charge is not None
        RefundBooking.book_refund_reversal(
            order,
            charge=refund.charge,
            amount=eur("100.00"),
            reference=refund.provider_reference,
        )

        staff_refund(order)

        assert books_of(order) == Books("100.00", ["100.00"])

    def test_nor_does_a_later_dispute_take_the_same_excess_again(self, staff):
        """The goods refunded by their line, and 60.00 of the other payment
        lost in a dispute: that took none of the sale. The refund fails, and
        disputes take all that is left. 100.00 of that is the sale."""
        order = sold(PAID["twice"])
        issue_receipt(order)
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

        dispute(order, staff, returned=True)

        assert books_of(order) == Books("100.00", ["100.00"])


class TestADisputeWithARefundInFlight:
    """A refund by lines takes none of the cent. Until it is settled or
    declined nobody knows whether the dispute took it."""

    @pytest.fixture
    def order(self, stripe_refunds, staff):
        order = sold(
            PAID["over"],
            paid_receipt_order(lines=(("24", "60.00"), ("24", "40.00"))),
        )
        issue_receipt(order)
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

        assert books_of(order) == Books("100.00", ["60.00", "40.00"])

    def test_the_claim_is_declined(self, order):
        claim = RefundAttempt.objects.live().get(order=order)
        refund_reconciliation._decline(claim, "declined")
        allocate_credit_sources()
        staff_refund(order)

        assert books_of(order) == Books("100.00", ["59.99", "40.01"])


def test_a_refund_in_flight_that_took_the_cent_leaves_none_for_the_dispute(
    stripe_refunds, staff
):
    """A refund of an amount takes the cent when it is made. The dispute of the
    rest is all goods, and is decided at once: the refund changes nothing."""
    order = sold(PAID["over"])
    issue_receipt(order)
    stripe_refunds.fail_with = stripe.APIConnectionError("x")
    staff_refund(order, "60.00")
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

    assert books_of(order) == Books("100.00", ["59.99", "40.01"])


@pytest.mark.parametrize(
    "paid", [("70.01",), ("70.00", "70.00")], ids=["over", "twice"]
)
def test_a_dispute_leaves_the_gift_cards_part_of_the_receipt(paid, staff):
    """20.00 by gift card, and more by card than the 70.00 left. The receipt
    has room for some of it, so the credit of the dispute took it from what
    the gift card paid."""
    order = sold(paid, points_order(gift="20.00"))
    issue_receipt(order)

    dispute(order, staff, returned=True)

    assert books_of(order) == Books("90.00", ["70.00"], turnover="20.00")


class TestWhatIsKeptOwesAReceipt:
    """Only the cent that a payment may fall short by, and still settle the
    order, is not kept. A payment that fell shorter is a part of the price."""

    def test_a_part_payment_given_back(self):
        order = sold(("60.00",))
        staff_refund(order)
        issue_receipt(order)

        assert books_of(order) == Books("40.00", ["40.00"], turnover="40.00")

    def test_a_part_payment_given_back_and_the_order_now_paid_on_delivery(self):
        """60.00 captured of 100.00 and refunded, then staff switched it to
        cash on delivery: the parcel leaves with its price owed."""
        order = sold(("60.00",))
        staff_refund(order)
        Order.objects.filter(pk=order.pk).update(
            pay_way=courier_cash_order().pay_way
        )
        order.refresh_from_db()
        issue_receipt(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("40.00")

    def test_a_cent_the_store_keeps(self):
        order = sold(PAID["exact"])
        staff_refund(order, "99.99")
        issue_receipt(order)

        assert books_of(order) == Books("0.01", [], turnover="0.01")

    def test_a_part_kept_of_a_payment_a_cent_short(self):
        order = sold(PAID["short"])
        staff_refund(order, "40.00")
        issue_receipt(order)

        assert books_of(order) == Books("60.00", [], turnover="60.00")

    def test_a_dispute_whose_goods_were_kept(self, staff):
        """All the money of a payment a cent short went back, and 59.99 of it
        without the goods."""
        order = sold(PAID["short"])
        staff_refund(order, "40.00")
        dispute(order, staff, returned=False)
        issue_receipt(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("60.00")

    def test_a_parcel_paid_on_delivery_whose_gift_card_went_back(self):
        """And its 10.00 of points. Nothing is captured yet, but the customer
        still owes the 70.00 left."""
        order = sold(PAID["exact"], points_order(gift="20.00"))
        PaymentTransaction.objects.filter(order=order).delete()
        Order.objects.filter(pk=order.pk).update(
            payment_status=PaymentStatus.PENDING, payment_id=""
        )
        order.refresh_from_db()
        RefundService.refund_order(order, amount=eur("30.00"))
        assert PaymentLedger.captured(order) == ZERO

        issue_receipt(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("70.00")
