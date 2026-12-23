"""The split of a claimed refund is fixed when it is claimed, whatever order
the claims settle, reverse or are credited in.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import stripe

from admin.dashboard.store import alerts
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import reversals as credit_reversals
from order.accounting.credit_allocation import room as credit_room
from order.accounting.credit_allocation_backfill import (
    backfill_credit_allocations,
)
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.exceptions import PaymentError
from order.models import (
    CreditAllocation,
    OrderHistory,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
)
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from tests.integration.order.credit_allocation.support import (
    credit_gross,
    decline_claim,
    mixed_order,
    pending_claim,
)
from tests.unit.admin.dashboard.test_store_widgets import _context, _superuser
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    paid_receipt_order,
    registered_receipt_of,
)
from tests.utils.stripe_refunds import FakeStripeRefunds

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestTheSplitIsFixedWhenClaimed:
    def test_a_claim_stores_its_allocation_under_the_headroom_left(self):
        order = mixed_order()

        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("30.00"))
            RefundService.refund_order(order, amount=eur("20.00"))

        first, second = order.refund_attempts.order_by("id")
        assert credit_records.allocation_of(refund_attempt=first) == {
            Decimal(24): Decimal("18.00"),
            Decimal(13): Decimal("12.00"),
        }
        # Pro rata over what was left after the first, to the cent.
        assert credit_records.allocation_of(refund_attempt=second) == {
            Decimal(24): Decimal("12.00"),
            Decimal(13): Decimal("8.00"),
        }
        assert credit_room.headroom(order) == {
            Decimal(24): Decimal("30.00"),
            Decimal(13): Decimal("20.00"),
        }

    def test_a_refund_the_receipt_cannot_hold_is_refused_before_money_moves(
        self,
    ):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )

        with mydata_enabled(), FakeAade(), FakeStripeRefunds() as api:
            registered_receipt_of(order)
            # A credit that took 60.00 of the receipt stands although the
            # provider reported the refund failed: the receipt, not the
            # ledger (which holds all 100.00 again), bounds the next credit.
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("60.00"), reference="re_60"
            )
            create_pending_credits(order.id)
            RefundBooking.book_refund_reversal(
                order, charge=charge, amount=eur("60.00"), reference="re_60"
            )
            with pytest.raises(PaymentError, match="holds only"):
                RefundService.refund_order(order, amount=eur("100.00"))

        assert api.calls == []
        assert not order.refund_attempts.exists()


class TestOrderIndependence:
    """The same refunds settled in any order issue the same credits."""

    @pytest.mark.parametrize("settled", [["A", "B"], ["B", "A"]])
    def test_the_credits_do_not_depend_on_the_settlement_order(self, settled):
        order = mixed_order()
        amounts = {"A": "30.00", "B": "20.00"}

        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            # Both refunds are claimed (in flight) before either settles.
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
                RefundService.refund_order(order, amount=eur(amounts["A"]))
                RefundService.refund_order(order, amount=eur(amounts["B"]))
            for name in settled:
                RefundBooking.book_refund(
                    order,
                    charge=charge,
                    amount=eur(amounts[name]),
                    reference=f"re_{name}",
                )
                create_pending_credits(order.id)

        assert {c.total.amount: credit_gross(c) for c in credits_of(order)} == {
            Decimal("30.00"): {
                Decimal(24): Decimal("18.00"),
                Decimal(13): Decimal("12.00"),
            },
            Decimal("20.00"): {
                Decimal(24): Decimal("12.00"),
                Decimal(13): Decimal("8.00"),
            },
        }


class TestAClaimBeforeTheReceiptBookedAfter:
    def test_it_keeps_its_room_and_is_credited_from_its_allocation(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )

        with mydata_enabled(), FakeAade():
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
                RefundService.refund_order(order, amount=eur("30.00"))
            [attempt] = order.refund_attempts.all()
            # Allocated against the order's lines: no receipt yet.
            assert credit_records.allocation_of(refund_attempt=attempt) == {
                Decimal(24): Decimal("18.00"),
                Decimal(13): Decimal("12.00"),
            }
            invoice = registered_receipt_of(order)
            # The receipt is not net of money still in flight.
            assert invoice.total.amount == Decimal("100.00")
            assert credit_room.headroom(order) == {
                Decimal("24.0"): Decimal("42.00"),
                Decimal("13.0"): Decimal("28.00"),
            }
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            create_pending_credits(order.id)

        [credit] = credits_of(order)
        assert credit_gross(credit) == {
            Decimal(24): Decimal("18.00"),
            Decimal(13): Decimal("12.00"),
        }


class TestAReversalFreesTheAllocation:
    def _booked(self, *, auto_submit: bool):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=auto_submit), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            if auto_submit:
                create_pending_credits(order.id)
        return order, charge

    def test_a_failed_refund_gives_its_room_back_unless_credited(self):
        order, charge = self._booked(auto_submit=False)
        assert credit_room.headroom_total(order) == Decimal("70.00")

        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("10.00"), reference="re_1"
        )

        # Scaled by what was reversed.
        assert credit_room.headroom_total(order) == Decimal("80.00")

    def test_a_refund_reversed_in_full_is_not_allocated_again(self):
        order, charge = self._booked(auto_submit=False)

        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )
        assert backfill_credit_allocations() == 0

        assert credit_room.headroom_total(order) == Decimal("100.00")

    def test_a_refund_that_was_credited_keeps_its_room(self):
        order, charge = self._booked(auto_submit=True)
        assert credits_of(order).count() == 1

        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )

        # The credit document stays: it records what the merchant owes.
        assert credit_room.headroom_total(order) == Decimal("70.00")


class TestCreditsAreIssuedNetOfReversals:
    def _booked(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
        return order, charge

    def test_a_partial_reversal_before_the_credit_is_credited_net(self):
        order, charge = self._booked()
        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("10.00"), reference="re_1"
        )

        with mydata_enabled(), FakeAade():
            create_pending_credits(order.id)

        [credit] = credits_of(order)
        assert credit.total.amount == Decimal("20.00")
        assert credit_gross(credit) == {
            Decimal(24): Decimal("12.00"),
            Decimal(13): Decimal("8.00"),
        }

    def test_a_full_reversal_before_the_credit_issues_none(self):
        order, charge = self._booked()
        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )

        with mydata_enabled(), FakeAade():
            create_pending_credits(order.id)
            assert not credits_of(order).exists()
            # Decided, and owing nothing: one row of amount zero.
            [zero] = CreditAllocation.objects.all()
            assert zero.amount.amount == 0
            assert credit_room.headroom_total(order) == Decimal("100.00")
            # The room is real: a later refund is credited in full.
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("100.00"), reference="re_2"
            )
            create_pending_credits(order.id)

        [credit] = credits_of(order)
        assert credit.total.amount == Decimal("100.00")

    def test_a_reversal_after_the_credit_stands_and_tells_the_accountant(self):
        order, charge = self._booked()
        with mydata_enabled(), FakeAade():
            create_pending_credits(order.id)
        [credit] = credits_of(order)

        RefundBooking.book_refund_reversal(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )

        credit.refresh_from_db()
        assert credit.total.amount == Decimal("30.00")
        assert credit_room.headroom_total(order) == Decimal("70.00")
        note = OrderHistory.objects.filter(order=order, change_type="NOTE")
        assert "re_1 failed" in note.latest("id").new_value["note"]
        assert list(credit_reversals.reversed_credits()) == [credit]

        titles = [
            str(alert["title"])
            for alert in _context(alerts.StoreAlerts, _superuser())["alerts"]
        ]
        assert "A refunded credit document was reversed" in titles


class TestTheHeadroomCountsTheCreditsThemselves:
    def test_an_issued_credit_counts_by_its_own_rows_not_its_sources(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            create_pending_credits(order.id)
        assert credit_room.headroom_total(order) == Decimal("70.00")

        # Whatever the source's allocation says, the document is what was
        # sent to AADE: the headroom reads it.
        CreditAllocation.objects.filter(refund=row).update(amount=eur("1.00"))

        assert credit_room.headroom(order) == {
            Decimal("24.0"): Decimal("42.00"),
            Decimal("13.0"): Decimal("28.00"),
        }


class TestALinkedBookedRefundKeepsOneAllocation:
    def test_linking_an_attempt_drops_the_allocation_of_its_booked_row(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
                RefundService.refund_order(order, amount=eur("30.00"))
            [attempt] = order.refund_attempts.all()
            # The provider's webhook books 29.00 (not the claimed 30.00):
            # it matches no attempt and is allocated as unclaimed money.
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("29.00"), reference="re_w"
            )
            assert credit_records.allocation_of(refund=row)
            # The answer to the call arrives: the same refund id.
            RefundBooking.book_refund(
                order,
                charge=charge,
                amount=eur("29.00"),
                reference="re_w",
                attempt=attempt,
            )

        assert credit_records.allocation_of(refund=row) == {}
        assert sum(
            credit_records.allocation_of(refund_attempt=attempt).values(),
            Decimal(0),
        ) == Decimal("29.00")
        assert credit_room.headroom_total(order) == Decimal("71.00")


class TestSmallCentsDoNotDependOnTheSettlementOrder:
    """The order dependence that really existed: a credit was spread over
    the rates when it was issued, so cents rounded differently for the same
    two refunds settled in the other order."""

    @pytest.mark.parametrize("settled", [["A", "B"], ["B", "A"]])
    def test_the_same_refunds_issue_the_same_credits(self, settled):
        order = paid_receipt_order(lines=(("24", "0.50"), ("13", "0.50")))
        amounts = {"A": "0.01", "B": "0.99"}

        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            charge = order.payment_transactions.get(
                kind=PaymentTransactionKind.CHARGE
            )
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
                RefundService.refund_order(order, amount=eur(amounts["A"]))
                RefundService.refund_order(order, amount=eur(amounts["B"]))
            for name in settled:
                RefundBooking.book_refund(
                    order,
                    charge=charge,
                    amount=eur(amounts[name]),
                    reference=f"re_{name}",
                )
                create_pending_credits(order.id)

        by_total = {c.total.amount: credit_gross(c) for c in credits_of(order)}
        assert by_total == {
            # Claimed first, A took the cent where the headroom rounds it.
            Decimal("0.01"): {Decimal(13): Decimal("0.01")},
            Decimal("0.99"): {
                Decimal(24): Decimal("0.50"),
                Decimal(13): Decimal("0.49"),
            },
        }


class TestAClaimDeclinedWhileTheProviderWasAsked:
    def test_a_refund_made_anyway_is_booked_unclaimed_never_revived(self):

        order = paid_receipt_order(lines=(("24", "100.00"),))
        claim = pending_claim(order, "30.00")
        stale = RefundAttempt.objects.get(pk=claim.pk)
        decline_claim(claim)

        with mydata_enabled(), FakeAade():
            RefundBooking.book_share(
                order, stale, eur("30.00"), "re_late", "late answer"
            )

        claim.refresh_from_db()
        assert claim.status == RefundAttemptStatus.DECLINED
        assert claim.refund_id is None
        row = order.payment_transactions.get(
            kind=PaymentTransactionKind.REFUND, provider_reference="re_late"
        )
        assert credit_records.is_allocated(refund=row)
