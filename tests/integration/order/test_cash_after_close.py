"""Cash that a courier's proof brings after its order closed unpaid (#1479).

The close credited the whole receipt and took the sale out of the turnover, so
the money is owed back and giving it back owes no credit of its own. AADE is
the only seam faked.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from django.utils import timezone, translation

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from order.accounting.credit_allocation.allocation import (
    allocate_order,
    owing_sources,
)
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models import Order
from order.models.credit_allocation import CreditAllocation
from order.models.retail_credit import CreditReason
from order.payments.ledger_entries import LedgerEntries
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.payments.overcharge import Overcharge
from order.payments.payment_review import PaymentReviewService
from order.payments.stored_value import StoredValues
from order.refunds.service import RefundService
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    paid_receipt_order,
    registered_receipt_of,
)

pytestmark = pytest.mark.django_db

TOTAL = Decimal("124.00")
GIFT = Decimal("40.00")


def _order(*, gift: Decimal = Decimal(0), **fields) -> Order:
    order = paid_receipt_order(
        lines=(("24", str(TOTAL)),), paid_online=False, **fields
    )
    if gift:
        Order.objects.filter(pk=order.pk).update(
            gift_card_amount=eur(str(gift)), amount_due=eur(str(TOTAL - gift))
        )
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=eur(str(gift))),
            kind=GiftCardTransactionKind.REDEEM,
            amount=-gift,
            order=order,
        )
        order.refresh_from_db()
    return order


def _collected(order: Order) -> CashSettlement:
    return OfflineSettlementService.settle_cod_payment(
        Order.objects.get(pk=order.pk),
        amount=order.amount_due,
        provider="acs_cod",
        reference="9900000001",
    )


def _refund(order: Order, reference: str, amount: str | None = None) -> None:
    RefundService.refund_order(
        Order.objects.get(pk=order.pk),
        amount=eur(amount) if amount else None,
        repayment_reference=reference,
    )


@pytest.fixture
def closed(request):
    """An order whose receipt AADE registered, closed unpaid, with the cash
    its courier then paid out."""
    gift = getattr(request, "param", Decimal(0))
    with mydata_enabled(), FakeAade():
        order = _order(gift=gift)
        registered_receipt_of(order)
        OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
        [credit] = credits_of(order)
        assert (credit.reason, credit.total.amount) == (
            CreditReason.SETTLEMENT,
            TOTAL,
        )
        assert _collected(order) is CashSettlement.AFTER_CLOSE
        yield order


def _stands(order: Order) -> tuple[str, bool, bool]:
    order = Order.objects.get(pk=order.pk)
    return (
        order.payment_status,
        order in Order.objects.refund_owed(),
        order in Order.objects.overcharged(),
    )


class TestTheRefund:
    def test_in_part_and_then_the_rest(self, closed):
        _refund(closed, "TRX-1", "24.00")
        assert _stands(closed) == (
            PaymentStatus.PARTIALLY_REFUNDED,
            True,
            False,
        )

        _refund(closed, "TRX-2")

        assert _stands(closed) == (PaymentStatus.REFUNDED, False, False)
        create_pending_credits(closed.pk)
        # The close credited it all, and nothing is credited twice.
        assert [c.total.amount for c in credits_of(closed)] == [TOTAL]

    def test_not_by_its_lines(self, closed):
        """Their credit would be a second one: the refusal names the amount
        that staff can give instead, as the note told them."""
        with (
            translation.override("en"),
            pytest.raises(PaymentError, match="goodwill refund of an amount"),
        ):
            RefundService.refund_order(
                Order.objects.get(pk=closed.pk),
                lines=[(closed.items.get(), 1)],
                repayment_reference="TRX-1",
            )

        assert _stands(closed) == (PaymentStatus.CANCELED, True, False)

    @pytest.mark.parametrize("closed", [GIFT], indirect=True)
    @pytest.mark.parametrize("amounts", [(None,), ("30.00", "60.00", None)])
    def test_with_a_gift_card_part(self, closed, amounts):
        """The money goes back first and then the gift card, by one door."""
        for number, amount in enumerate(amounts):
            _refund(closed, f"TRX-{number}", amount)

        assert _stands(closed) == (PaymentStatus.REFUNDED, False, False)
        assert StoredValues.stored_value(closed).left == 0
        create_pending_credits(closed.pk)
        assert [c.total.amount for c in credits_of(closed)] == [TOTAL]

    def test_the_close_is_credited_after_a_refund_in_part(self):
        """The receipt reaches AADE late: its credit is for the whole of it,
        whatever went back meanwhile."""
        order = _order()
        with mydata_enabled(), FakeAade():
            invoice = registered_receipt_of(order)
            type(invoice).objects.update(mydata_mark=None)
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )
            _collected(order)
            _refund(order, "TRX-1", "24.00")
            assert not credits_of(order).exists()

            type(invoice).objects.update(mydata_mark=invoice.mydata_mark)
            create_pending_credits(order.pk)

        [credit] = credits_of(order)
        assert (credit.reason, credit.total.amount) == (
            CreditReason.SETTLEMENT,
            TOTAL,
        )

    @pytest.mark.parametrize("closed", [GIFT], indirect=True)
    def test_a_gift_card_given_back_without_an_allocation(self, closed):
        """What a release that knew no allocations left behind."""
        _refund(closed, "TRX-1")
        CreditAllocation.objects.filter(
            order=closed, refund_attempt__isnull=False
        ).delete()
        assert owing_sources(closed)

        assert allocate_order(Order.objects.get(pk=closed.pk)) == 2

        assert not CreditAllocation.objects.filter(
            order=closed, amount__gt=0
        ).exists()
        assert not CreditAllocation.objects.filter(
            order=closed, uncovered__gt=0
        ).exists()


class TestTheFlagIsReadUnderTheLock:
    """Whoever books may have loaded the order before another payment or
    refund moved its flag."""

    def test_a_refund_loaded_before_the_cash_clears_it(self):
        with mydata_enabled(), FakeAade():
            order = _order()
            registered_receipt_of(order)
            OrderLifecycleService.update_order_status(
                order, OrderStatus.RETURNED
            )
            early = Order.objects.get(pk=order.pk)
            _collected(order)

            RefundService.refund_order(early, repayment_reference="TRX-1")

            assert _stands(order) == (PaymentStatus.REFUNDED, False, False)

    def test_cash_loaded_before_a_refund_sets_it(self, closed):
        early = Order.objects.get(pk=closed.pk)
        assert early.overcharged_at is not None
        _refund(closed, "TRX-1")
        assert _stands(closed) == (PaymentStatus.REFUNDED, False, False)

        OfflineSettlementService.settle_cod_payment(
            early,
            amount=eur("5.00"),
            provider="boxnow_cod",
            reference="9900000002",
        )

        assert _stands(closed)[1:] == (True, False)


class TestTheLastCent:
    def test_of_a_closed_order_is_owed_and_goes_back(self, closed):
        _refund(closed, "TRX-1", "123.99")
        assert _stands(closed) == (
            PaymentStatus.PARTIALLY_REFUNDED,
            True,
            False,
        )

        _refund(closed, "TRX-2")

        assert _stands(closed) == (PaymentStatus.REFUNDED, False, False)
        create_pending_credits(closed.pk)
        assert [c.total.amount for c in credits_of(closed)] == [TOTAL]

    @pytest.mark.parametrize(
        ("more", "over"), [("0.01", False), ("0.02", True)]
    )
    def test_of_a_sale_is_rounding(self, more, over):
        order = _order()

        OfflineSettlementService.settle_cod_payment(
            order,
            amount=order.amount_due + eur(more),
            provider="acs_cod",
            reference="9900000001",
        )

        assert _stands(order) == (PaymentStatus.COMPLETED, False, over)


class TestWhatAnOrderIsFor:
    def test_a_refund_before_the_close_was_of_a_sale(self):
        """Only money the order holds from the close on is owed for nothing:
        an allocation is read as it stood at its own moment."""
        order = _order()
        LedgerEntries.record_charge(
            order, amount=eur("10.00"), provider="stripe", reference="pi_early"
        )
        order.refresh_from_db()
        assert order.overcharged_at is None
        [row] = order.payment_transactions.filter(
            kind=PaymentTransactionKind.CHARGE
        )

        from_the_close = timezone.now() + timedelta(minutes=1)
        order.closed_unpaid_at = from_the_close
        after = type(row)(pk=row.pk + 1, created_at=from_the_close)
        before = type(row)(
            pk=row.pk + 1, created_at=from_the_close - timedelta(seconds=1)
        )

        assert Overcharge.excess_held(order, before=before) == 0
        assert Overcharge.excess_held(order, before=after) == Decimal("10.00")

    def test_a_late_online_payment_is_one_alert_and_one_list(self, monkeypatch):
        twice, late = MagicMock(), MagicMock()
        monkeypatch.setattr(Overcharge, "_alert_overcharge", twice)
        monkeypatch.setattr(
            PaymentReviewService, "alert_payment_after_cancel", late
        )
        order = _order()
        order.status = OrderStatus.CANCELED
        order.save()
        LedgerEntries.record_charge(
            order,
            amount=order.amount_due,
            provider="viva_wallet",
            reference="viva_late",
        )
        PaymentReviewService.record_payment_after_cancel(
            order, payment_id="viva_late", payment_method="viva_wallet"
        )

        assert _stands(order) == (PaymentStatus.COMPLETED, True, False)
        twice.assert_not_called()
        late.assert_called_once_with(
            order.pk, payment_id="viva_late", payment_method="viva_wallet"
        )
