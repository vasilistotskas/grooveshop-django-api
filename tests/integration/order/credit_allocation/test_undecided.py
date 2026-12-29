"""A source that waits for a claim still pending, and what waits with it."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
import stripe

from order.accounting.chargebacks import (
    decide_chargebacks,
)
from order.accounting.credit_allocation import allocation as credit_allocation
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation_backfill import (
    backfill_credit_allocations,
)
from order.accounting.credit_documents import create_pending_credits
from order.accounting.invoicing import (
    generate_invoice,
)
from order.accounting.receipt_rules import (
    ReceiptDeferred,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.receipt import ReceiptFlag
from order.exceptions import PaymentError
from order.models import (
    Invoice,
    Order,
    OrderHistory,
    PaymentTransaction,
)
from order.models.refund_attempt import (
    RefundAttemptStatus,
)
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import (
    generate_order_invoice,
)
from tests.integration.order.credit_allocation.support import (
    decline_claim,
    duplicate_payment,
    pending_claim,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestASourceTheReceiptCannotHoldIsMarkedOnce:
    def test_it_is_allocated_to_nothing_and_noted_once(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("100.00"), reference="re_1"
            )
            # The receipt is full: this one finds no room.
            late, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("5.00"), reference="re_2"
            )

            assert credit_records.is_allocated(refund=late)
            assert credit_records.allocation_of(refund=late) == {}
            assert backfill_credit_allocations() == 0
            create_pending_credits(order.id)
            create_pending_credits(order.id)

        notes = OrderHistory.objects.filter(
            order=order, new_value__note__icontains="receipt holds"
        )
        assert notes.count() == 1
        assert not [
            n.new_value["note"]
            for n in OrderHistory.objects.filter(
                order=order,
                new_value__note__icontains="No credit document could be issued",
            )
        ]
        assert credits_of(order).count() == 1


class TestRoomHeldByAClaimInFlightIsOnlyTemporary:
    """A PENDING claim holds room that is not spent: a source booked while
    it holds the room is decided once the claim resolves, never cut to zero
    for good."""

    def test_a_refund_booked_meanwhile_is_allocated_and_credited_after(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
                RefundService.refund_order(order, amount=eur("100.00"))
            [claim] = order.refund_attempts.all()
            late, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_30"
            )

            # Not decided: no row says "owes nothing".
            assert not credit_records.is_allocated(refund=late)
            assert allocate_credit_sources() == 0

            claim.status = RefundAttemptStatus.DECLINED
            claim.save(update_fields=["status"])
            assert allocate_credit_sources() == 1

        assert sum(credit_records.allocation_of(refund=late).values()) == (
            Decimal("30.00")
        )
        [credit] = credits_of(order)
        assert credit.total.amount == Decimal("30.00")

    def test_room_taken_by_settled_sources_is_final(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("100.00"), reference="re_1"
            )
            late, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("5.00"), reference="re_2"
            )

        assert credit_records.is_allocated(refund=late)
        assert credit_records.allocation_of(refund=late) == {}


class TestAReceiptWaitsForUndecidedMoney:
    """A source a PENDING claim keeps undecided cannot be netted by the
    receipt, and once the receipt row exists it is never credited: the
    receipt is issued after the claim resolves."""

    def test_the_receipt_is_deferred_then_issued_net(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            claim = pending_claim(order, "100.00")
            late, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_30"
            )
            mark_shipped(order)

            with pytest.raises(ReceiptDeferred):
                generate_invoice(order)
            assert not Invoice.objects.filter(order=order).exists()
            assert generate_order_invoice(order.id) is False
            order.refresh_from_db()
            assert order.metadata["receipt_deferred"] is True
            # Still waiting: nothing is asked for.
            allocate_credit_sources()
            assert not Invoice.objects.filter(order=order).exists()

            decline_claim(claim)
            allocate_credit_sources()

        invoice = Invoice.objects.get(order=order)
        assert invoice.total.amount == Decimal("70.00")
        order.refresh_from_db()
        assert "receipt_deferred" not in order.metadata
        assert credit_records.is_allocated(refund=late)

    def test_a_duplicate_given_back_before_the_receipt_is_not_a_return(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        duplicate = duplicate_payment(order)
        RefundBooking.book_refund(
            order, charge=duplicate, amount=eur("100.00"), reference="re_dup"
        )
        mark_shipped(order)

        with mydata_enabled(), FakeAade():
            invoice = generate_invoice(order)

        assert invoice.total.amount == Decimal("100.00")


class TestOneRuleForUndecided:
    def test_excess_held_by_a_pending_claim_is_not_final(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            duplicate_payment(order)
            claim = pending_claim(order, "100.00")
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("50.00"), reference="re_50"
            )

            assert not credit_records.is_allocated(refund=row)

            # The claim never moved money: the duplicate is still there to
            # be given back first, so the 50.00 is not the sale.
            decline_claim(claim)
            create_pending_credits(order.id)

        assert credit_records.allocation_of(refund=row) == {}
        assert not credits_of(order).exists()

    def test_a_younger_source_never_takes_the_room_an_older_one_waits_for(
        self,
    ):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            pending_claim(order, "60.00")
            older, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("50.00"), reference="re_50"
            )
            younger, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("40.00"), reference="re_40"
            )

            assert not credit_records.is_allocated(refund=older)
            assert not credit_records.is_allocated(refund=younger)

            # The claim settles: the 60.00 took its room, then the older
            # refund gets what is left, and the younger finds none.
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("60.00"), reference="re_60"
            )

        assert sum(credit_records.allocation_of(refund=older).values()) == (
            Decimal("40.00")
        )
        assert credit_records.allocation_of(refund=younger) == {}

    def test_a_new_claim_is_refused_while_an_older_source_waits(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade(), FakeStripeRefunds() as api:
            registered_receipt_of(order)
            duplicate_payment(order)
            pending_claim(order, "60.00")
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("50.00"), reference="re_50"
            )
            assert not credit_records.is_allocated(refund=row)
            calls = len(api.calls)

            with pytest.raises(PaymentError, match="waiting for"):
                RefundService.refund_order(order, amount=eur("5.00"))

        assert len(api.calls) == calls

    def test_the_settlement_credit_waits_while_a_source_is_undecided(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            pending_claim(order, "100.00")
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_30"
            )
            Order.objects.filter(pk=order.pk).update(payment_status="REFUNDED")

            create_pending_credits(order.id)

        assert not credits_of(order).exists()

    def test_two_decisions_decided_in_one_pass_note_the_cap_once(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("90.00"), reference="re_90"
            )
            for i in range(2):
                PaymentTransaction.objects.create(
                    order=order,
                    kind=PaymentTransactionKind.CHARGEBACK,
                    provider="stripe",
                    provider_reference=f"dp_{i}",
                    amount=eur("8.00"),
                    charge=charge,
                )
            decide_chargebacks(order.id, goods_returned=True, user=staff)

        assert (
            OrderHistory.objects.filter(
                order=order, new_value__note__icontains="receipt holds"
            ).count()
            == 1
        )


class TestTheDeferredFlagFollowsTheReceipt:
    def test_a_receipt_that_became_unissuable_stops_being_asked_for(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            claim = pending_claim(order, "100.00")
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_30"
            )
            mark_shipped(order)
            assert generate_order_invoice(order.id) is False
            order.refresh_from_db()
            assert order.metadata["receipt_deferred"] is True

            # The claim ends up refunding 70: with the 30, the whole sale.
            # There is no sale left to document.
            decline_claim(claim)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("70.00"), reference="re_70"
            )
            allocate_credit_sources()

        order.refresh_from_db()
        assert not Invoice.objects.filter(order=order).exists()
        assert "receipt_deferred" not in order.metadata


class TestAWaitIsOnlyForWhatChangesTheOutcome:
    def test_a_refund_beyond_what_a_pending_claim_holds_is_not_held_up(self):
        """The duplicate is 100 and a claim of 10 holds part of it: a new
        refund of 5 takes 5 of the duplicate under either outcome of the
        claim, so it goes through."""
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            duplicate_payment(order)
            pending_claim(order, "10.00")
            with FakeStripeRefunds():
                RefundService.refund_order(order, amount=eur("5.00"))

        assert order.refund_attempts.filter(amount="5.00").exists()

    def test_a_refund_the_claim_could_change_still_waits(self):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            duplicate_payment(order)
            pending_claim(order, "60.00")
            with (
                FakeStripeRefunds(),
                pytest.raises(PaymentError, match="waiting for"),
            ):
                RefundService.refund_order(order, amount=eur("70.00"))


class TestTheDeferredFlagMeansWaitingForUndecidedSources:
    def test_it_is_cleared_when_the_receipt_is_asked_for_again(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        Order.objects.filter(pk=order.pk).update(
            metadata={ReceiptFlag.DEFERRED: True}
        )

        with patch("order.tasks.periodic.dispatch_on_commit") as dispatch:
            allocate_credit_sources()

        order.refresh_from_db()
        assert ReceiptFlag.DEFERRED not in order.metadata
        dispatch.assert_called_once()

    def test_it_stays_while_a_source_is_undecided(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        pending_claim(order, "60.00")
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("50.00"), reference="re_50"
        )
        Order.objects.filter(pk=order.pk).update(
            metadata={ReceiptFlag.DEFERRED: True}
        )
        assert credit_allocation.undecided(order)

        with patch("order.tasks.periodic.dispatch_on_commit") as dispatch:
            allocate_credit_sources()

        order.refresh_from_db()
        assert order.metadata[ReceiptFlag.DEFERRED] is True
        dispatch.assert_not_called()
