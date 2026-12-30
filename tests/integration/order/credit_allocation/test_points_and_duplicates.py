"""What owes no credit: points, and the part of a refund that gives back a
duplicate payment.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import stripe

from order.accounting.chargebacks import (
    decide_chargebacks,
)
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import room as credit_room
from order.accounting.credit_allocation_backfill import (
    backfill_credit_allocations,
)
from order.accounting.credit_documents import create_pending_credits
from order.accounting.receipt_rules import (
    fully_refunded_before_receipt,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    CreditAllocation,
    Invoice,
    OrderHistory,
    RetailCredit,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.payments.ledger_entries import LedgerEntries
from order.payments.overcharge import Overcharge
from order.refunds.booking import RefundBooking
from order.refunds.payout import RefundPayout
from order.refunds.service import RefundService
from order.tasks.periodic import allocate_credit_sources
from tests.integration.order.credit_allocation.support import (
    duplicate_payment,
    pending_claim,
    points_order,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestPointsOweNoCredit:
    """Points are a discount: the receipt does not hold their value, so a
    refund's points share neither takes room nor owes a credit."""

    def test_a_full_refund_of_an_order_paid_partly_with_points_succeeds(self):
        order = points_order()

        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            invoice = registered_receipt_of(order)
            assert invoice.total.amount == Decimal("90.00")
            result = RefundService.refund_order(order)
            create_pending_credits(order.id)

        # The card is paid back and the points are restored.
        assert result.complete
        assert result.refunded.amount == Decimal("90.00")
        assert result.stored is not None
        assert result.stored.amount == Decimal("10.00")
        provider, stored = order.refund_attempts.order_by("id")
        assert credit_records.allocation_of(refund_attempt=provider) == {
            Decimal(24): Decimal("90.00")
        }
        assert credit_records.allocation_of(refund_attempt=stored) == {}
        [credit] = credits_of(order)
        assert credit.total.amount == Decimal("90.00")
        assert credit_room.headroom_total(order) == Decimal("0.00")

    def test_a_gift_card_is_payment_and_stays_in_the_allocation(self):
        order = points_order(gift="20.00")

        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            registered_receipt_of(order)
            result = RefundService.refund_order(order)
            create_pending_credits(order.id)

        # 70 by card + 20 gift card + 10 points = the 100 of goods.
        assert result.value_returned.amount == Decimal("100.00")
        assert sum(
            (c.total.amount for c in credits_of(order)), Decimal(0)
        ) == Decimal("90.00")
        assert credits_of(order).count() == 2
        assert credit_room.headroom_total(order) == Decimal("0.00")

    def test_points_restored_before_the_receipt_are_not_paid_back(self):

        order = points_order()
        attempt = RefundAttempt.objects.create(
            order=order,
            kind=RefundAttemptKind.STORED_VALUE,
            amount=eur("10.00"),
        )
        RefundPayout._return_stored_value(order, attempt, "points back")

        # 10.00 of points are back; the 90.00 that was paid is still held.
        assert not fully_refunded_before_receipt(order)


class TestADuplicatePaymentOwesNoCredit:
    """A refund pays the excess the ledger holds back first: that part gives
    a duplicate payment back, it does not reverse the sale, so it takes no
    room on the receipt and gets no credit document."""

    def test_the_duplicate_is_refundable_after_the_sale_took_its_room(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))

        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            registered_receipt_of(order)
            duplicate_payment(order)
            first = RefundService.refund_order(order, amount=eur("100.00"))
            second = RefundService.refund_order(order, amount=eur("100.00"))
            create_pending_credits(order.id)

        assert first.complete
        assert second.complete
        a_first, a_second = order.refund_attempts.order_by("id")
        # The first 100.00 gave the duplicate back: nothing owed.
        assert credit_records.allocation_of(refund_attempt=a_first) == {}
        assert credit_records.is_allocated(refund_attempt=a_first)
        assert credit_records.allocation_of(refund_attempt=a_second) == {
            Decimal(24): Decimal("100.00")
        }
        [credit] = credits_of(order)
        assert credit.total.amount == Decimal("100.00")

    def test_a_duplicate_booked_by_a_webhook_is_not_allocated(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))

        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            duplicate = duplicate_payment(order)
            row, _ = RefundBooking.book_refund(
                order,
                charge=duplicate,
                amount=eur("100.00"),
                reference="re_dup",
            )
            create_pending_credits(order.id)

        assert credit_records.allocation_of(refund=row) == {}
        assert credit_records.is_allocated(refund=row)
        assert not credits_of(order).exists()
        assert credit_room.headroom_total(order) == Decimal("100.00")
        # Allocated to nothing is not "never allocated": no alarm, and the
        # backfill leaves it alone.
        assert not OrderHistory.objects.filter(
            order=order,
            new_value__note__icontains="No credit document could be issued",
        ).exists()
        assert backfill_credit_allocations() == 0


class TestTheExcessIsReadAtTheSourcesOwnMoment:
    def test_a_later_refund_does_not_give_an_older_one_more_excess(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            duplicate = duplicate_payment(order)
            # The duplicate is paid back, then 50.00 of the sale.
            first, _ = RefundBooking.book_refund(
                order,
                charge=duplicate,
                amount=eur("100.00"),
                reference="re_dup",
            )
            second, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("50.00"), reference="re_50"
            )
            CreditAllocation.objects.all().delete()

            assert backfill_credit_allocations() == 2

        assert credit_records.allocation_of(refund=first) == {}
        assert sum(credit_records.allocation_of(refund=second).values()) == (
            Decimal("50.00")
        )


class TestASettledClaimKeepsItsExcessWhereverItsRowFalls:
    """A claim holds the excess from when it was MADE, whether it settles
    or is declined, never from when its refund row was written."""

    def test_a_refund_waiting_for_a_claim_that_settles_owes_the_sale(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            duplicate_payment(order)
            # The claim takes the duplicate (a zero row), then a dashboard
            # refund of the sale is booked while it is still PENDING.
            claim = pending_claim(order, "100.00")
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("60.00"), reference="re_60"
            )
            assert not credit_records.is_allocated(refund=row)

            # The claim settles: its refund row is written AFTER the
            # dashboard refund, and the claim is no longer live.
            RefundBooking.book_refund(
                order,
                charge=claim.charge,
                amount=eur("100.00"),
                reference="re_claim",
                attempt=claim,
            )

        assert sum(credit_records.allocation_of(refund=row).values()) == (
            Decimal("60.00")
        )


def _credited_gross(order) -> Decimal:

    return sum(
        (
            Decimal(row["gross"])
            for credit in RetailCredit.objects.filter(order=order)
            for row in credit.vat_breakdown
        ),
        Decimal(0),
    )


class TestASourceOwesTheSameWheneverItIsDecided:
    """Everything a source's decision reads is as it stood at the source's
    own cut: later reversals and disputes never change what it owes."""

    def test_a_reversal_after_the_cut_does_not_change_the_excess(self):
        """Sale 100. A goods refund of 80. A claim of 5 times out. The
        customer pays 100 again and 50 of it is given back (it waits for the
        claim). The provider then reverses 70 of the 80, and the claim
        settles. The 50 gave the duplicate back whenever it is decided;
        the goods returned are 10 + 5, so the receipt is 85."""

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            with FakeStripeRefunds() as api:
                RefundBooking.book_refund(
                    order,
                    charge=charge,
                    amount=eur("80.00"),
                    reference="re_80",
                )
                api.fail_with = stripe.APIConnectionError("x")
                RefundService.refund_order(order, amount=eur("5.00"))
                api.fail_with = None
                claim = RefundAttempt.objects.live().get(order=order)
                dup, _ = LedgerEntries.record_charge(
                    order,
                    amount=eur("100.00"),
                    provider="stripe",
                    reference="pi_d",
                )
                RefundBooking.book_refund(
                    order, charge=dup, amount=eur("50.00"), reference="re_dup"
                )
                RefundBooking.book_refund_reversal(
                    order,
                    charge=charge,
                    amount=eur("70.00"),
                    reference="re_80",
                )
                order.refresh_from_db()
                RefundBooking.book_share(
                    order, claim, claim.amount, "re_c", claim.reason
                )
                allocate_credit_sources()
                registered_receipt_of(order)

        assert Invoice.objects.get(order=order).total.amount == Decimal("85.00")

    @pytest.mark.parametrize("receipt_first", [True, False])
    def test_an_undecided_chargeback_does_not_change_a_duplicate_refund(
        self, receipt_first
    ):
        """Sale 100, a lost dispute of 30 not yet decided, a duplicate
        payment of 100 given back, then staff say the goods came back. The
        customer kept 70 of goods: the credits total 30, whichever of the
        receipt and the decision came first."""

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled(auto_submit=False), FakeAade():
            if receipt_first:
                registered_receipt_of(order)
            LedgerEntries.record_chargeback(
                order, charge=charge, amount=eur("30.00"), reference="dp_1"
            )
            dup, _ = LedgerEntries.record_charge(
                order,
                amount=eur("100.00"),
                provider="stripe",
                reference="pi_d",
            )
            RefundBooking.book_refund(
                order, charge=dup, amount=eur("100.00"), reference="re_dup"
            )
            decide_chargebacks(order.id, goods_returned=True, user=staff)
            if not receipt_first:
                registered_receipt_of(order)
            allocate_credit_sources()
            create_pending_credits(order.id)

        receipt = Invoice.objects.get(order=order).total.amount
        assert receipt - _credited_gross(order) == Decimal("70.00")

    def test_a_chargeback_whose_goods_were_kept_never_eats_a_duplicate(self):
        """Goods kept means the receipt stands: the money the dispute took
        is sale money lost, and the duplicate given back is all excess."""

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            LedgerEntries.record_chargeback(
                order, charge=charge, amount=eur("30.00"), reference="dp_1"
            )
            dup, _ = LedgerEntries.record_charge(
                order,
                amount=eur("100.00"),
                provider="stripe",
                reference="pi_d",
            )
            RefundBooking.book_refund(
                order, charge=dup, amount=eur("100.00"), reference="re_dup"
            )
            decide_chargebacks(order.id, goods_returned=False, user=staff)
            allocate_credit_sources()
            create_pending_credits(order.id)

        assert _credited_gross(order) == Decimal(0)
        assert Invoice.objects.get(order=order).total.amount == Decimal(
            "100.00"
        )

    def test_the_overcharge_does_not_depend_on_the_chargeback_decision(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            LedgerEntries.record_chargeback(
                order, charge=charge, amount=eur("30.00"), reference="dp_1"
            )
            LedgerEntries.record_charge(
                order,
                amount=eur("100.00"),
                provider="stripe",
                reference="pi_d",
            )
            order.refresh_from_db()
            undecided = Overcharge.excess_held(order)
            decide_chargebacks(order.id, goods_returned=True, user=staff)
            returned = Overcharge.excess_held(order)

        assert undecided == returned == Decimal("100.00")
        assert order.overcharged_at is not None
