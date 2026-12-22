"""Which tender and provider a refund by lines pays, and what it records."""

from __future__ import annotations

from decimal import Decimal

import pytest

from order.accounting.credit_allocation.pieces import Piece, split_over_shares
from order.accounting.taxation import ChargeKind
from order.enum.payment_transaction import PaymentTransactionKind
from order.exceptions import PaymentError
from order.models.refund_attempt import (
    RefundReason,
)
from order.payments.stored_value import StoredValues
from order.refunds.service import RefundService
from tests.integration.order.refund_by_lines.support import (
    CAT_13,
    CAT_24,
    allocated_lines,
    category_gross,
    euros,
    issue_receipt,
    lines_order,
    sold_item,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.viva import CANCEL_SUCCESS, FakeVivaApi

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


class TestGiftCardsAndPointsFollowTheRefundedLines:
    def test_the_provider_is_paid_first_and_the_rest_goes_back_to_the_card(
        self,
    ):
        # 100.00 of goods, 60.00 on a gift card and 40.00 by card.
        order = lines_order(gift="60.00")
        item24 = sold_item(order, "24")

        with mydata_enabled(), FakeAade() as aade, FakeStripeRefunds() as api:
            issue_receipt(order)
            result = RefundService.refund_order(order, lines=[(item24, 1)])

        # The 60.00 line: 40.00 through the provider, 20.00 back on the card.
        assert api.amounts == [4000]
        assert result.refunded == euros("40.00")
        assert result.stored == euros("20.00")
        attempts = list(order.refund_attempts.order_by("id"))
        assert [a.amount for a in attempts] == [euros("40.00"), euros("20.00")]
        # Every share's credit holds the rate of the line it pays for.
        assert len(aade.credits) == 2
        for credit in aade.credits:
            assert set(category_gross(credit)) == {CAT_24}
        assert sum(c.net + c.vat for c in aade.credits) == Decimal("60.00")
        assert (
            order.payment_transactions.filter(
                kind=PaymentTransactionKind.REFUND
            ).count()
            == 1
        )
        assert StoredValues.stored_value(order).returned == Decimal("20.00")

    def test_a_line_split_over_two_shares_carries_its_value_on_both(self):
        order = lines_order(lines=(("13", "50.00", 2),), gift="60.00")
        item = sold_item(order, "13")

        with FakeStripeRefunds():
            RefundService.refund_order(order, lines=[(item, 2)])

        rows = allocated_lines().filter(order=order)
        assert sorted(row.amount.amount for row in rows) == [
            Decimal("40.00"),
            Decimal("60.00"),
        ]
        assert {row.quantity for row in rows} == {2}


class TestSplitOverShares:
    def test_a_piece_is_cut_where_a_share_ends_and_both_parts_name_the_request(
        self,
    ):
        piece = Piece(
            kind=ChargeKind.GOODS,
            rate=Decimal("13.00"),
            amount=Decimal("30.00"),
            item_pk=1,
            quantity=3,
            line_claimed=Decimal("30.00"),
            line_carried=Decimal("5.00"),
        )
        ship = Piece(
            kind=ChargeKind.SHIPPING,
            rate=Decimal("24.00"),
            amount=Decimal("5.00"),
        )

        first, second = split_over_shares(
            [piece, ship], [Decimal("20.00"), Decimal("15.00")]
        )

        assert [(p.amount, p.quantity) for p in first] == [
            (Decimal("20.00"), 3)
        ]
        assert [(p.kind, p.amount, p.quantity) for p in second] == [
            (ChargeKind.GOODS, Decimal("10.00"), 3),
            (ChargeKind.SHIPPING, Decimal("5.00"), 0),
        ]
        # What the request claimed of the line is on both parts.
        assert {
            (p.line_claimed, p.line_carried)
            for p in [*first, *second]
            if p.kind == ChargeKind.GOODS
        } == {(Decimal("30.00"), Decimal("5.00"))}


class TestProviders:
    def test_stripe_is_called_with_the_line_amount_and_the_attempt_key(self):
        order = lines_order()

        with FakeStripeRefunds() as stripe_api:
            RefundService.refund_order(
                order, lines=[(sold_item(order, "13"), 1)]
            )

        assert stripe_api.amounts == [4000]
        [attempt] = order.refund_attempts.all()
        assert stripe_api.keys == [f"refund-{attempt.idempotency_key}"]

    def test_viva_is_asked_to_cancel_the_line_amount(self):
        order = lines_order(provider="viva_wallet")
        item = sold_item(order, "13")

        with (
            mydata_enabled(),
            FakeAade() as aade,
            FakeVivaApi(cancel=(200, CANCEL_SUCCESS)) as viva,
        ):
            issue_receipt(order)
            result = RefundService.refund_order(order, lines=[(item, 1)])

        assert result.complete
        [delete] = viva.deletes
        assert viva.query(delete)["amount"] == ["4000"]
        [credit] = aade.credits
        assert category_gross(credit) == {CAT_13: Decimal("40.00")}


class TestCashOnDelivery:
    def test_the_repayment_reference_is_needed_and_the_credit_follows_the_lines(
        self,
    ):
        order = lines_order(paid_online=False)
        item = sold_item(order, "13")

        with mydata_enabled(), FakeAade() as aade:
            issue_receipt(order)
            with pytest.raises(PaymentError, match="Say how the cash"):
                RefundService.refund_order(order, lines=[(item, 1)])
            result = RefundService.refund_order(
                order,
                lines=[(item, 1)],
                reason_code=RefundReason.RETURNED,
                repayment_reference="IBAN-TRANSFER-1",
            )

        assert result.complete
        [row] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND
        )
        assert row.amount == euros("40.00")
        [credit] = aade.credits
        assert category_gross(credit) == {CAT_13: Decimal("40.00")}


class TestTheReasonIsPickedFromAList:
    def test_the_category_and_the_note_are_kept(self):
        order = lines_order()

        with FakeStripeRefunds():
            RefundService.refund_order(
                order,
                lines=[(sold_item(order, "13"), 1)],
                reason="Box was crushed",
                reason_code=RefundReason.DAMAGED,
            )

        [attempt] = order.refund_attempts.all()
        assert attempt.reason_code == RefundReason.DAMAGED
        assert attempt.reason == "Arrived damaged or defective: Box was crushed"
        [refund] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.REFUND
        )
        assert refund.description == attempt.reason

    def test_a_refund_made_before_the_list_keeps_its_text(self):
        order = lines_order()

        with FakeStripeRefunds():
            RefundService.refund_order(
                order, amount=euros("10.00"), reason="old free text"
            )

        [attempt] = order.refund_attempts.all()
        assert attempt.reason_code == ""
        assert attempt.reason == "old free text"
