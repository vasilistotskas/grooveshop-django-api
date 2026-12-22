"""Money nobody claimed (webhook refunds, old releases, the periodic task) is
allocated by the same rules.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
import stripe
from django.conf import settings

from giftcard.models import GiftCardTransaction
from order.accounting.chargebacks import (
    decide_chargebacks,
)
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import room as credit_room
from order.accounting.credit_allocation_backfill import (
    backfill_credit_allocations,
)
from order.accounting.credit_documents import create_pending_credits
from order.accounting.invoicing import (
    generate_invoice,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    CreditAllocation,
    Order,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.refunds.booking import RefundBooking
from order.refunds.claim_allocation import RefundClaimAllocation
from order.refunds.payout import RefundPayout
from order.refunds.service import RefundService
from order.tasks.periodic import allocate_credit_sources
from tests.integration.order.credit_allocation.support import (
    credit_gross,
    duplicate_payment,
    mixed_order,
    points_order,
)
from tests.integration.order.test_chargeback_credit import _chargeback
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


class TestUnclaimedMoneyIsAllocatedWhenBooked:
    def test_a_webhook_refund_gets_pro_rata_over_the_headroom_then(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )

        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("50.00"), reference="re_x"
            )
            create_pending_credits(order.id)

        assert credit_records.allocation_of(refund=row) == {
            Decimal(24): Decimal("30.00"),
            Decimal(13): Decimal("20.00"),
        }
        assert Decimal(credits_of(order).get().total.amount) == Decimal("50.00")


def _rows(**source) -> list[tuple]:
    return sorted(
        (r.rate, r.amount.amount, r.moved_at)
        for r in CreditAllocation.objects.filter(**source)
    )


class TestTheBackfill:
    """Money booked before allocations existed is allocated by the
    migration to exactly what booking it would have allocated."""

    def test_a_booked_refund_gets_what_booking_it_gave(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            first, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            second, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("20.00"), reference="re_2"
            )
        booked = (_rows(refund=first), _rows(refund=second))
        CreditAllocation.objects.all().delete()

        assert backfill_credit_allocations() == 2

        assert (_rows(refund=first), _rows(refund=second)) == booked
        assert backfill_credit_allocations() == 0

    def test_a_refund_booked_before_the_receipt_nets_it(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        row, _ = RefundBooking.book_refund(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )
        booked = _rows(refund=row)
        CreditAllocation.objects.all().delete()

        backfill_credit_allocations()

        assert _rows(refund=row) == booked
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
        assert invoice.total.amount == Decimal("70.00")

    def test_a_credited_refund_is_never_allocated(self):
        order = mixed_order()
        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            registered_receipt_of(order)
            RefundService.refund_order(order, amount=eur("30.00"))
            create_pending_credits(order.id)
        CreditAllocation.objects.all().delete()

        assert backfill_credit_allocations() == 0

        assert not CreditAllocation.objects.exists()
        # The document itself holds the room.
        assert credit_room.headroom_total(order) == Decimal("70.00")

    def test_a_chargeback_decision_gets_what_deciding_it_gave(self):

        order = mixed_order()
        staff = UserAccountFactory(is_staff=True, is_superuser=True)
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            _chargeback(order, "40.00")
            [decision] = decide_chargebacks(
                order.id, goods_returned=True, user=staff
            )
        decided = _rows(decision=decision)
        assert decided
        CreditAllocation.objects.all().delete()

        assert backfill_credit_allocations() == 1

        assert _rows(decision=decision) == decided

    def test_a_pending_provider_attempt_holds_its_room(self):
        order = mixed_order()
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
                RefundService.refund_order(order, amount=eur("30.00"))
        [attempt] = order.refund_attempts.all()
        claimed = _rows(refund_attempt=attempt)
        CreditAllocation.objects.all().delete()

        assert backfill_credit_allocations() == 1

        assert _rows(refund_attempt=attempt) == claimed

    def test_a_refund_reversed_in_part_is_allocated_net(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(auto_submit=False), FakeAade():
            registered_receipt_of(order)
            row, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            RefundBooking.book_refund_reversal(
                order, charge=charge, amount=eur("10.00"), reference="re_1"
            )
        scaled = _rows(refund=row)
        CreditAllocation.objects.all().delete()

        backfill_credit_allocations()

        assert _rows(refund=row) == scaled
        assert sum(r[1] for r in scaled) == Decimal("20.00")


class TestAnAttemptStatesItsStatus:
    def test_a_declined_attempt_holds_no_room(self):
        order = mixed_order()
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            with FakeStripeRefunds(
                fail_with=stripe.InvalidRequestError("no", "x")
            ):
                RefundService.refund_order(order, amount=eur("30.00"))
        [attempt] = order.refund_attempts.all()
        assert attempt.status == RefundAttemptStatus.DECLINED
        assert credit_room.headroom_total(order) == Decimal("100.00")


class TestEveryWritePathAllocatesFirst:
    """What nobody allocated (a release that did not know about allocations
    booked it) is decided before a write path reads or takes the room."""

    def test_the_credit_documents_allocate_what_is_missing_then_issue(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            CreditAllocation.objects.all().delete()
            create_pending_credits(order.id)

        assert credit_gross(credits_of(order).get()) == {
            Decimal(24): Decimal("18.00"),
            Decimal(13): Decimal("12.00"),
        }

    def test_a_receipt_issued_before_the_first_task_run_is_net(self):

        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        RefundBooking.book_refund(
            order, charge=charge, amount=eur("30.00"), reference="re_1"
        )
        # What the previous release booked: the row, no allocation.
        CreditAllocation.objects.all().delete()
        Order.objects.filter(pk=order.pk).update(status="SHIPPED")

        with mydata_enabled(), FakeAade():
            invoice = generate_invoice(Order.objects.get(pk=order.pk))

        assert invoice.total.amount == Decimal("70.00")
        assert CreditAllocation.objects.filter(refund__isnull=False).exists()

    def test_an_older_unallocated_source_takes_its_room_before_a_new_claim(
        self,
    ):
        order = paid_receipt_order(lines=(("24", "100.00"),))
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade(), FakeStripeRefunds() as api:
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("60.00"), reference="re_old"
            )
            duplicate_payment(order)
            CreditAllocation.objects.all().delete()

            # 100.00 of the 140.00 claimed is the duplicate; the other 40.00
            # is the sale's, and the older refund must have its 60.00 of the
            # receipt first (it is allocated before the claim is judged).
            RefundService.refund_order(order, amount=eur("140.00"))

        assert api.calls
        old = order.payment_transactions.get(provider_reference="re_old")
        assert credit_records.allocation_of(refund=old) == {
            Decimal(24): Decimal("60.00")
        }
        assert credit_room.headroom_total(order) == Decimal("0.00")


class TestASettledAttemptWithoutItsRefundHoldsNothing:
    def test_the_attempt_that_lost_the_refund_to_another_drops_its_room(self):

        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        first, second = (
            RefundAttempt.objects.create(
                order=order, charge=charge, amount=eur("30.00")
            )
            for _ in range(2)
        )
        RefundClaimAllocation._allocate_claim(order, [first])
        RefundClaimAllocation._allocate_claim(order, [second])
        assert credit_room.headroom_total(order) == Decimal("40.00")
        RefundBooking.book_refund(
            order,
            charge=charge,
            amount=eur("30.00"),
            reference="re_1",
            attempt=first,
        )

        # The second overlapped run finds the same refund (nothing in the
        # provider's answer ties it to an attempt): it is settled without
        # a link, and its room goes with it.
        RefundBooking.book_refund(
            order,
            charge=charge,
            amount=eur("30.00"),
            reference="re_1",
            attempt=second,
        )

        second.refresh_from_db()
        assert second.status == RefundAttemptStatus.SETTLED
        assert not CreditAllocation.objects.filter(
            refund_attempt=second
        ).exists()
        assert credit_room.headroom_total(order) == Decimal("70.00")

    def test_the_backfill_gives_a_settled_attempt_with_no_refund_nothing(self):

        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        RefundAttempt.objects.create(
            order=order,
            charge=charge,
            amount=eur("30.00"),
            status=RefundAttemptStatus.SETTLED,
        )

        assert backfill_credit_allocations() == 0

        assert credit_room.headroom_total(order) == Decimal("100.00")


class TestSourcesBookedByTheOldReleaseAreAllocatedAfterwards:
    """The previous release keeps serving after the migration, so what it
    books has no allocation until ``allocate_credit_sources`` runs."""

    def test_the_task_allocates_them_and_the_credit_follows(self):

        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_1"
            )
            # What the old release booked: the row, no allocation, and a
            # credit pass that skipped it.
            CreditAllocation.objects.all().delete()
            assert not credits_of(order).exists()

            assert allocate_credit_sources() == 1
            assert allocate_credit_sources() == 0

        assert credit_gross(credits_of(order).get()) == {
            Decimal(24): Decimal("18.00"),
            Decimal(13): Decimal("12.00"),
        }

    def test_it_is_in_the_beat_schedule_through_the_fanout(self):

        entry = settings.CELERY_BEAT_SCHEDULE["allocate-credit-sources"]

        assert entry["task"] == "tenant.tasks.fanout_allocate_credit_sources"


class TestTheBackfillUsesTheLiveRules:
    def test_a_credited_source_is_counted_by_its_document_only(self):
        order = mixed_order()
        charge = order.payment_transactions.get(
            kind=PaymentTransactionKind.CHARGE
        )
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            RefundBooking.book_refund(
                order, charge=charge, amount=eur("30.00"), reference="re_a"
            )
            create_pending_credits(order.id)
            # The old release books another 65.00 with no allocation.
            late, _ = RefundBooking.book_refund(
                order, charge=charge, amount=eur("65.00"), reference="re_b"
            )
            CreditAllocation.objects.filter(refund=late).delete()

            assert backfill_credit_allocations() == 1

        # 100.00 less the 30.00 document leaves 70.00 of room: the 65.00 fits
        # whole (the credited refund's own rows are not counted twice).
        assert sum(credit_records.allocation_of(refund=late).values()) == (
            Decimal("65.00")
        )

    def test_a_duplicate_payment_refund_is_not_allocated(self):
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
            CreditAllocation.objects.all().delete()

            assert backfill_credit_allocations() == 1

        assert credit_records.allocation_of(refund=row) == {}
        assert credit_records.is_allocated(refund=row)
        assert credit_room.headroom_total(order) == Decimal("100.00")


def _legacy_gift_return(order):
    """A gift card return the previous release booked: no allocation."""

    attempt = RefundAttempt.objects.create(
        order=order,
        kind=RefundAttemptKind.STORED_VALUE,
        amount=eur("30.00"),
    )
    RefundPayout._return_stored_value(order, attempt, "old release")
    CreditAllocation.objects.filter(refund_attempt=attempt).delete()
    return attempt


class TestALegacyStoredValueReturnIsAllocated:
    def test_a_receipt_issued_afterwards_is_net_of_it(self):

        order = points_order(gift="20.00")
        _legacy_gift_return(order)
        allocate_credit_sources()
        Order.objects.filter(pk=order.pk).update(status="SHIPPED")
        with mydata_enabled(), FakeAade():
            invoice = generate_invoice(Order.objects.get(pk=order.pk))

        # 100 goods, less 10 of points (a discount), less 20 given back.
        assert invoice.total.amount == Decimal("70.00")

    def test_one_returned_after_the_receipt_is_credited(self):

        order = points_order(gift="20.00")
        with mydata_enabled(), FakeAade():
            registered_receipt_of(order)
            _legacy_gift_return(order)
            allocate_credit_sources()
            create_pending_credits(order.id)

        assert credits_of(order).exists()

    def test_one_returned_before_the_receipt_is_left_alone(self):

        order = points_order(gift="20.00")
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
        attempt = _legacy_gift_return(order)
        GiftCardTransaction.objects.filter(refund_attempt=attempt).update(
            created_at=invoice.created_at - timedelta(hours=1)
        )

        allocate_credit_sources()

        assert not CreditAllocation.objects.filter(
            refund_attempt=attempt
        ).exists()
