"""The receipt's room and the allocation rows a refund by lines writes."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import stripe
from django.db.models import Sum

from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.accounting.credit_allocation import records as credit_records
from order.accounting.credit_allocation import room as credit_room
from order.accounting.credit_documents import (
    CreditExceedsReceiptError,
    credit_breakdown,
)
from order.accounting.invoicing import (
    generate_invoice,
)
from order.exceptions import PaymentError
from order.models import (
    CreditAllocation,
    Order,
    OrderItem,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptStatus,
    RefundReason,
)
from order.refunds.refund_lines import paid_units
from order.refunds.resume import RefundResume
from order.refunds.service import RefundService
from tests.integration.order.refund_by_lines.support import (
    CAT_13,
    CAT_24,
    allocated_lines,
    category_gross,
    dialog_request,
    euros,
    issue_receipt,
    lines_order,
    sold_item,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestTheReceiptHeadroomSimulatesTheCreditsToCome:
    def test_a_refund_before_the_receipt_is_netted_at_its_own_rate(self):
        order = lines_order()

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )
            invoice = issue_receipt(order)
            # The 13% item went back before the receipt: it is not on it,
            # and the 24% row is whole (not cut in proportion).
            assert [Decimal(r["rate"]) for r in invoice.vat_breakdown] == [
                Decimal(24)
            ]
            assert Decimal(invoice.vat_breakdown[0]["gross"]) == Decimal(
                "60.00"
            )
            # A legitimate return after it fits.
            result = RefundService.refund_order(
                order, lines=[(sold_item(order, "24"), 1)]
            )

        assert result.complete
        [credit] = aade.credits
        assert category_gross(credit) == {CAT_24: Decimal("60.00")}

    def test_a_bare_refund_before_the_receipt_still_nets_in_proportion(self):
        order = lines_order()

        with mydata_enabled(), FakeAade(), FakeStripeRefunds():
            RefundService.refund_order(order, amount=euros("50.00"))
            invoice = issue_receipt(order)

        assert {
            Decimal(r["rate"]): Decimal(r["gross"])
            for r in invoice.vat_breakdown
        } == {Decimal(24): Decimal("30.00"), Decimal(13): Decimal("20.00")}

    def test_a_goodwill_refund_whose_credit_is_not_issued_yet_counts(self):
        order = lines_order()

        with mydata_enabled(), FakeAade(), FakeStripeRefunds() as api:
            # A receipt row exists, not registered with AADE: no credit is
            # issued for what follows, and the check applies all the same.
            generate_invoice(order)
            RefundService.refund_order(order, amount=euros("50.00"))
            with pytest.raises(PaymentError, match="holds only"):
                RefundService.refund_order(
                    order, lines=[(sold_item(order, "13"), 1)]
                )

        assert len(api.calls) == 1

    def test_credit_breakdown_never_spills_a_capped_rate_onto_another(self):
        receipt = [
            {
                "rate": "24.00",
                "subtotal": "48.39",
                "vat": "11.61",
                "gross": "60.00",
            },
            {
                "rate": "13.00",
                "subtotal": "35.40",
                "vat": "4.60",
                "gross": "40.00",
            },
        ]
        prior = [
            [
                {
                    "rate": "13.00",
                    "subtotal": "26.55",
                    "vat": "3.45",
                    "gross": "30.00",
                }
            ]
        ]
        lines = {
            Decimal("24.00"): Decimal("60.00"),
            Decimal("13.00"): Decimal("40.00"),
        }

        with pytest.raises(CreditExceedsReceiptError):
            credit_breakdown(receipt, prior, Decimal("100.00"), lines)

    def test_a_stored_share_that_returned_less_takes_its_lines_in_proportion(
        self,
    ):
        receipt = [
            {
                "rate": "24.00",
                "subtotal": "48.39",
                "vat": "11.61",
                "gross": "60.00",
            },
            {
                "rate": "13.00",
                "subtotal": "35.40",
                "vat": "4.60",
                "gross": "40.00",
            },
        ]
        lines = {
            Decimal("24.00"): Decimal("60.00"),
            Decimal("13.00"): Decimal("40.00"),
        }

        rows = credit_breakdown(receipt, [], Decimal("50.00"), lines)

        assert {r["rate"]: r["gross"] for r in rows} == {
            "24.00": "30.00",
            "13.00": "20.00",
        }


class TestLinesWorthNothing:
    def _free_gift_order(self):
        return lines_order(lines=(("24", "60.00", 1), ("13", "0.00", 1)))

    def test_a_free_gift_is_offered_and_returns_to_the_shelf_only(
        self, order_admin, staff
    ):
        order = self._free_gift_order()
        gift = sold_item(order, "13")
        request = dialog_request(
            staff,
            {
                f"quantity_{gift.pk}": "1",
                "restock": "on",
                "reason": RefundReason.RETURNED,
            },
        )

        with FakeStripeRefunds() as api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert api.calls == []
        gift.refresh_from_db()
        assert gift.refunded_quantity == 1
        assert not allocated_lines().exists()

    def test_without_the_restock_there_is_nothing_to_do(
        self, order_admin, staff
    ):
        order = self._free_gift_order()
        gift = sold_item(order, "13")
        request = dialog_request(
            staff,
            {f"quantity_{gift.pk}": "1", "reason": RefundReason.RETURNED},
        )

        with FakeStripeRefunds() as api:
            order_admin.refund_payment(request, object_id=order.pk)

        assert api.calls == []
        gift.refresh_from_db()
        assert gift.refunded_quantity == 0

    def test_the_free_gift_next_to_a_paid_line_adds_no_money(self):
        order = self._free_gift_order()

        with FakeStripeRefunds():
            result = RefundService.refund_order(
                order,
                lines=[
                    (sold_item(order, "13"), 1),
                    (sold_item(order, "24"), 1),
                ],
            )

        assert result.value_returned == euros("60.00")


class TestAStoredShareThatReturnedLess:
    def test_its_lines_are_scaled_to_what_it_returned(self):
        order = lines_order(lines=(("13", "100.00", 1),), gift="60.00")
        item = sold_item(order, "13")
        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 1)])
        stored = order.refund_attempts.get(kind="STORED_VALUE")
        assert stored.allocations.get().amount == euros("60.00")

        credit_records.scale(Decimal("50.00"), refund_attempt=stored)

        assert stored.allocations.get().amount == euros("50.00")
        # The unreturned 10.00 is refundable again, not held.
        assert paid_units(order)[item.pk].held == Decimal("90.00")

    def test_a_share_that_returned_nothing_holds_nothing(self):
        order = lines_order(lines=(("13", "100.00", 1),), gift="60.00")
        with FakeStripeRefunds():
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )
        stored = order.refund_attempts.get(kind="STORED_VALUE")

        credit_records.scale(Decimal(0), refund_attempt=stored)

        assert not stored.allocations.filter(amount__gt=0).exists()


class TestTheLinesWriteTheirOwnAllocation:
    """What the rework to credit allocations (PR 530) fixed for lines: the
    room is stored at the claim, so no later credit and no clock changes
    what a refund holds."""

    def test_a_declined_attempt_frees_its_units_and_a_pending_one_never_lets_go(
        self,
    ):
        order = lines_order(lines=(("13", "20.00", 2),))
        item = sold_item(order, "13")

        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, lines=[(item, 2)])
        [pending] = order.refund_attempts.all()
        # Two hours later the claim still holds its lines: there is no timer.
        RefundAttempt.objects.filter(pk=pending.pk).update(
            created_at=pending.created_at - timedelta(hours=2)
        )
        with (
            FakeStripeRefunds(),
            pytest.raises(PaymentError, match="paid back"),
        ):
            RefundService.refund_order(order, lines=[(item, 1)])
        assert paid_units(order)[item.pk].held == Decimal("40.00")

        # Declined, its units are on offer again at once.
        RefundAttempt.objects.filter(pk=pending.pk).update(
            status=RefundAttemptStatus.DECLINED
        )
        assert paid_units(order) == {}
        with FakeStripeRefunds():
            result = RefundService.refund_order(order, lines=[(item, 2)])
        assert result.complete

    def test_lines_credit_only_their_own_rates_after_an_earlier_goodwill_refund(
        self,
    ):
        order = lines_order(lines=(("24", "60.00", 1), ("13", "20.00", 2)))
        item = sold_item(order, "13")

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds() as api:
            issue_receipt(order)
            # A goodwill 20.00 is claimed first and its answer is lost: it
            # holds 12.00 of the 24% and 8.00 of the 13% on the receipt.
            api.fail_with = stripe.APIConnectionError("x")
            RefundService.refund_order(order, amount=euros("20.00"))
            api.fail_with = None
            # The lines settle first, so their credit is issued first.
            RefundService.refund_order(order, lines=[(item, 1)])
            # The goodwill claim settles after; its credit is the split it
            # was allocated, not what the lines left behind.
            RefundService.refund_order(order, amount=euros("20.00"))

        goodwill, lines = sorted(
            aade.credits, key=lambda c: len(category_gross(c))
        )[::-1]
        assert category_gross(lines) == {CAT_13: Decimal("20.00")}
        assert category_gross(goodwill) == {
            CAT_24: Decimal("12.00"),
            CAT_13: Decimal("8.00"),
        }

    def test_a_line_paid_partly_with_points_cannot_be_refunded_again(self):
        # A 100.00 line, 10.00 of it paid with points (a discount: the
        # receipt holds 90.00), 40.00 with a gift card, 50.00 by card.
        user = UserAccountFactory(num_addresses=0)
        order = lines_order(
            lines=(("13", "100.00", 1),), gift="40.00", user=user
        )
        item = sold_item(order, "13")
        OrderItem.objects.filter(pk=item.pk).update(
            discount_allocation=euros("10.00")
        )
        Order.objects.filter(pk=order.pk).update(
            loyalty_discount=euros("10.00"), amount_due=euros("50.00")
        )
        order.payment_transactions.update(amount=euros("50.00"))
        PointsTransaction.objects.create(
            user=user, points=10_000, transaction_type=TransactionType.EARN
        )
        PointsTransaction.objects.create(
            user=user,
            points=-1000,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
        )
        order.refresh_from_db()

        with FakeStripeRefunds():
            result = RefundService.refund_order(order, lines=[(item, 1)])
            assert result.complete
            # 50.00 by card, then 40.00 split over the gift card (32.00) and
            # the points (8.00): only the first 82.00 is room on the receipt.
            room = CreditAllocation.objects.counting().filter(order=order)
            assert room.aggregate(total=Sum("amount"))["total"] == Decimal(
                "82.00"
            )
            # The line has had its whole 90.00 back, points included.
            assert paid_units(order)[item.pk].held == Decimal("90.00")
            with pytest.raises(PaymentError, match="paid back"):
                RefundService.refund_order(order, lines=[(item, 1)])

    def test_a_goodwill_amount_waits_for_the_claim_that_holds_its_room(self):
        order = lines_order(lines=(("24", "60.00", 1), ("13", "40.00", 1)))
        real = credit_room.allocate_pro_rata

        def short_unless_released(order, amount, **kwargs):
            if kwargs.get("settled_only") or kwargs.get("released"):
                return real(order, amount, **kwargs)
            return {}

        with FakeStripeRefunds() as api:
            api.fail_with = stripe.APIConnectionError("x")
            RefundService.refund_order(order, amount=euros("20.00"))
            api.fail_with = None
            with (
                patch.object(
                    credit_room,
                    "allocate_pro_rata",
                    short_unless_released,
                ),
                pytest.raises(PaymentError, match="waiting for"),
            ):
                RefundService.refund_order(order, amount=euros("10.00"))
            # Short with every claim released too: a final refusal.
            with (
                patch.object(
                    credit_room,
                    "allocate_pro_rata",
                    lambda *_a, **_k: {},
                ),
                pytest.raises(PaymentError, match="holds only"),
            ):
                RefundService.refund_order(order, amount=euros("10.00"))

    def test_the_dialog_reads_a_lines_retry_as_the_locked_path_does(self):
        order = lines_order()
        item = sold_item(order, "13")
        with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
            RefundService.refund_order(order, lines=[(item, 1)])
        [pending] = order.refund_attempts.all()

        # The named retry resumes the lines refund; a bare amount of the
        # same value never does (its shares carry a request id).
        assert RefundResume.resumes_a_refund(
            order, None, retry_request_id=pending.request_id
        )
        assert not RefundResume.resumes_a_refund(order, euros("40.00"))
        assert not RefundResume.resumes_a_refund(
            order, None, retry_request_id=uuid.uuid4()
        )
