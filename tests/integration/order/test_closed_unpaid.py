"""An order that closed unpaid is no sale, whatever is given back for it.

A cash-on-delivery parcel the customer refused, or a parcel that came back
with its cash uncollected, takes its whole sale out of the turnover in the
month it came back. The order may have been paid in part with a gift card or
with points; those go back through the real refund path, before the parcel is
back or after, and change neither the total nor a month that is over.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from io import StringIO

import pytest
from django.apps import apps
from django.core.management import call_command
from django.test import TestCase

from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.closed_unpaid_backfill import (
    backfill_closed_unpaid,
    find_closed_unpaid,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.lifecycle.service import OrderLifecycleService
from order.models import (
    ChargebackDecision,
    Order,
    OrderHistory,
    PaymentTransaction,
    RefundAttempt,
)
from order.models.refund_attempt import RefundAttemptKind, RefundAttemptStatus
from order.payments.offline_settlement import (
    CashSettlement,
    OfflineSettlementService,
)
from order.refunds.service import RefundService
from order.reporting.turnover import Bucket, figures
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.discounts import snapshot_discounts
from tests.utils.migrations import migrate_to
from tests.utils.mydata_lifecycle import eur
from tests.utils.orders import courier_cash_order
from tests.utils.stripe_refunds import FakeStripeRefunds
from tests.utils.turnover import snapshot_sale
from user.factories import UserAccountFactory
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

D = Decimal
GIFT, POINTS, CASH_ONLY = "gift card", "points", "cash only"


def _at(month: int) -> datetime:
    """Noon on the 15th of *month*, 2026."""
    return datetime(2026, month, 15, 12, tzinfo=UTC)


def _sent(paid_with: str = CASH_ONLY, *, card: bool = False) -> Order:
    """A 124.00 order sent in March: 50.00 of it paid with a gift card, or
    10.00 with points, or nothing; the rest is cash on delivery, or with
    *card* already paid by Stripe."""
    gift = D("50.00") if paid_with == GIFT else D(0)
    points = D("10.00") if paid_with == POINTS else D(0)
    due = eur(str(D("124.00") - gift - points))
    user = UserAccountFactory(num_addresses=0)
    fields = {
        "user": user,
        "status": OrderStatus.SHIPPED,
        "shipping_price": eur("0"),
        "payment_method_fee": eur("0"),
        "amount_due": due,
        "gift_card_amount": eur(str(gift)),
        "loyalty_discount": eur(str(points)),
    }
    order = (
        OrderFactory(
            num_order_items=0,
            pay_way=PayWayFactory.create_online_payment(),
            payment_status=PaymentStatus.COMPLETED,
            payment_id="pi_closed",
            **fields,
        )
        if card
        else courier_cash_order(
            payment_status=PaymentStatus.PENDING,
            payment_id="",
            payment_method="",
            **fields,
        )
    )
    order.items.create(
        product=ProductFactory(vat=VatFactory(value=D(24))),
        price=eur("124.00"),
        quantity=1,
        vat_rate=D(24),
    )
    if card:
        PaymentTransactionFactory(
            order=order, amount=due, provider_reference="pi_closed"
        )
    if gift:
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=eur(str(gift))),
            kind=GiftCardTransactionKind.REDEEM,
            amount=-gift,
            order=order,
        )
    if points:
        PointsTransaction.objects.create(
            user=user, points=1000, transaction_type=TransactionType.EARN
        )
        PointsTransaction.objects.create(
            user=user,
            points=-1000,
            transaction_type=TransactionType.REDEEM,
            reference_order=order,
        )
    snapshot_discounts(order)
    snapshot_sale(order, _at(3))
    return _fresh(order)


def _fresh(order: Order) -> Order:
    return Order.objects.get(pk=order.pk)


def _came_back(order: Order, month: int) -> Order:
    order = _fresh(order)
    OrderLifecycleService.update_order_status(order, OrderStatus.RETURNED)
    order = _fresh(order)
    if order.closed_unpaid_at is not None:
        assert order.closed_unpaid_at == order.status_updated_at
        Order.objects.filter(pk=order.pk).update(
            closed_unpaid_at=_at(month), status_updated_at=_at(month)
        )
    return _fresh(order)


def _given_back(order: Order, month: int, amount: str | None = None) -> Order:
    """Refund *amount* of what the order paid (all of it), in *month*."""
    seen = set(GiftCardTransaction.objects.values_list("pk", flat=True))
    RefundService.refund_order(
        _fresh(order), eur(amount) if amount else None, reason="given back"
    )
    GiftCardTransaction.objects.exclude(pk__in=seen).update(
        created_at=_at(month)
    )
    PaymentTransaction.objects.filter(
        order=order, kind=PaymentTransactionKind.REFUND
    ).update(created_at=_at(month))
    return _fresh(order)


def _returns() -> dict[int, Decimal]:
    """Gross returned per month of 2026, the months that have any."""
    rows = figures(date(2026, 1, 1), date(2026, 12, 31), Bucket.MONTH)
    result: dict[int, Decimal] = {}
    for row in rows:
        if row.returns_gross:
            assert row.period is not None
            result[row.period.month] = row.returns_gross
    return result


def _turnover() -> Decimal:
    [year] = figures(date(2026, 1, 1), date(2026, 12, 31), None)
    return year.gross


class TestTheSaleIsTakenBackWhole:
    @pytest.mark.parametrize(
        ("paid_with", "sale"),
        [(GIFT, "124.00"), (POINTS, "114.00"), (CASH_ONLY, "124.00")],
    )
    def test_in_the_month_the_parcel_came_back(self, paid_with, sale):
        order = _came_back(_sent(paid_with), 4)

        assert order.payment_status == PaymentStatus.CANCELED
        assert _returns() == {4: D(sale)}
        assert _turnover() == D(0)

    @pytest.mark.parametrize(
        ("paid_with", "sale"), [(GIFT, "124.00"), (POINTS, "114.00")]
    )
    def test_and_stays_so_when_the_value_is_given_back_later(
        self, paid_with, sale
    ):
        order = _given_back(_came_back(_sent(paid_with), 4), 6)

        assert order.payment_status == PaymentStatus.CANCELED
        assert _returns() == {4: D(sale)}
        assert _turnover() == D(0)

    def test_what_went_back_before_the_parcel_is_not_taken_twice(self):
        order = _given_back(_sent(GIFT), 4)
        assert order.payment_status == PaymentStatus.PENDING

        order = _came_back(order, 5)

        assert order.payment_status == PaymentStatus.CANCELED
        assert _returns() == {4: D("50.00"), 5: D("74.00")}
        assert _turnover() == D(0)

    def test_points_given_back_before_the_parcel_change_nothing(self):
        order = _given_back(_sent(POINTS), 4)

        _came_back(order, 5)

        assert _returns() == {5: D("114.00")}
        assert _turnover() == D(0)

    def test_a_card_given_back_in_parts_around_the_return(self):
        order = _given_back(_sent(GIFT), 4, "20.00")
        order = _came_back(order, 5)
        _given_back(order, 6, "30.00")

        assert _returns() == {4: D("20.00"), 5: D("104.00")}
        assert _turnover() == D(0)

    def test_closing_the_order_as_refunded_moves_no_month(self):
        order = _given_back(_came_back(_sent(GIFT), 4), 6)

        OrderLifecycleService.update_order_status(order, OrderStatus.REFUNDED)

        assert _fresh(order).closed_unpaid_at == _at(4)
        assert _returns() == {4: D("124.00")}

    def test_net_and_vat_add_up_to_nothing(self):
        _came_back(_given_back(_sent(GIFT), 4, "33.33"), 5)

        [year] = figures(date(2026, 1, 1), date(2026, 12, 31), None)
        assert (year.turnover, year.net_vat) == (D(0), D(0))

    def test_a_lost_dispute_from_before_is_not_taken_twice(self):
        """A charge that did not match the order was booked and left it
        unpaid; its dispute was decided as goods returned."""
        order = _sent()
        charge = PaymentTransactionFactory(order=order, amount=eur("100.00"))
        lost = PaymentTransactionFactory(
            order=order,
            kind=PaymentTransactionKind.CHARGEBACK,
            amount=eur("100.00"),
            charge=charge,
        )
        ChargebackDecision.objects.create(chargeback=lost, goods_returned=True)
        ChargebackDecision.objects.filter(chargeback=lost).update(
            decided_at=_at(4)
        )

        _came_back(order, 5)

        assert _returns() == {4: D("100.00"), 5: D("24.00")}
        assert _turnover() == D(0)


class TestAPaidOrderIsRefundedAsBefore:
    @pytest.mark.parametrize(
        ("paid_with", "money"), [(GIFT, "124.00"), (POINTS, "114.00")]
    )
    def test_a_prepaid_order_is_taken_back_by_its_refund(
        self, paid_with, money
    ):
        with FakeStripeRefunds():
            order = _came_back(_sent(paid_with, card=True), 4)
            assert order.closed_unpaid_at is None
            assert _returns() == {}

            order = _given_back(order, 6)

        assert order.payment_status == PaymentStatus.REFUNDED
        assert _returns() == {6: D(money)}
        assert _turnover() == D(0)

    def test_a_prepaid_order_refunded_before_it_came_back(self):
        with FakeStripeRefunds():
            order = _came_back(_given_back(_sent(GIFT, card=True), 4), 5)

        assert order.closed_unpaid_at is None
        assert _returns() == {4: D("124.00")}
        assert _turnover() == D(0)

    def test_the_courier_still_pays_out_after_a_gift_card_went_back(self):
        order = _given_back(_sent(GIFT), 4, "20.00")

        settled = OfflineSettlementService.settle_cod_payment(
            order, amount=eur("74.00"), provider="acs_cod", reference="V-1"
        )

        assert settled is CashSettlement.PAID
        assert _fresh(order).payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert order.payment_transactions.get().amount == eur("74.00")
        assert _returns() == {4: D("20.00")}
        assert _turnover() == D("104.00")

    def test_a_payout_with_nothing_given_back_completes_the_payment(self):
        order = _sent()

        OfflineSettlementService.settle_cod_payment(
            order, amount=eur("124.00"), provider="acs_cod", reference="V-2"
        )

        assert _fresh(order).payment_status == PaymentStatus.COMPLETED

    def test_a_bank_transfer_after_a_gift_card_went_back(self):
        order = _sent(GIFT)
        order.pay_way = PayWayFactory(settlement=PaySettlement.OFFLINE_TRANSFER)
        order.save(update_fields=["pay_way"])
        order = _given_back(order, 4, "20.00")

        OfflineSettlementService.confirm_offline_payment(
            order,
            amount=eur("74.00"),
            reference="BANK-1",
            courier="",
            confirmed_by="staff",
        )

        assert order.payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert _fresh(order).payment_status == PaymentStatus.PARTIALLY_REFUNDED
        # The history says when it was paid (``settlements``).
        assert OrderHistory.objects.settlements().filter(order=order).exists()
        assert _turnover() == D("104.00")


def _before_the_column(order: Order, **fields) -> Order:
    """*order* as the release without the column left it."""
    Order.objects.filter(pk=order.pk).update(closed_unpaid_at=None, **fields)
    OrderHistory.objects.filter(
        order=order, new_value__status=OrderStatus.RETURNED
    ).update(created_at=_at(4))
    return _fresh(order)


class TestTheBackfill:
    def test_a_refused_parcel_takes_its_last_status_change(self):
        order = _before_the_column(_came_back(_sent(), 4))

        found = backfill_closed_unpaid(apps)

        assert found.closed == {order.pk: _at(4)}
        assert (found.miscounted, found.unclear) == ([], [])
        assert _fresh(order).closed_unpaid_at == _at(4)
        assert _returns() == {4: D("124.00")}

    @pytest.mark.parametrize("status", ["REFUNDED", "PARTIALLY_REFUNDED"])
    def test_a_sale_that_was_counted_again_is_taken_back(self, status):
        order = _given_back(_came_back(_sent(GIFT), 4), 6)
        _before_the_column(
            order,
            payment_status=status,
            status=OrderStatus.REFUNDED,
            status_updated_at=_at(7),
        )
        assert _returns() == {6: D("50.00")}

        found = backfill_closed_unpaid(apps)

        assert found.closed == {order.pk: _at(4)}
        assert found.miscounted == [order.pk]
        assert _returns() == {4: D("124.00")}

    def test_an_order_nothing_decides_is_named_and_left(self):
        refunded = _before_the_column(
            _came_back(_sent(), 4), payment_status=PaymentStatus.REFUNDED
        )
        undated = _before_the_column(
            _came_back(_sent(), 4), status_updated_at=None
        )

        found = backfill_closed_unpaid(apps)

        assert found.closed == {}
        assert found.unclear == [refunded.pk, undated.pk]
        assert not Order.objects.filter(closed_unpaid_at__isnull=False).exists()

    @pytest.mark.parametrize("sign", ["marked paid", "delivered"])
    def test_one_whose_cash_may_have_been_collected_is_named(self, sign):
        order = _sent(GIFT)
        if sign == "delivered":
            OrderLifecycleService.update_order_status(
                order, OrderStatus.DELIVERED
            )
        order = _given_back(_came_back(order, 4), 6)
        _before_the_column(
            order,
            payment_status=PaymentStatus.REFUNDED,
            payment_method="acs_cod" if sign == "marked paid" else "",
        )

        found = backfill_closed_unpaid(apps)

        assert (found.closed, found.unclear) == ({}, [order.pk])
        assert _returns() == {6: D("50.00")}

    def test_a_canceled_payment_is_stamped_also_after_a_delivery(self):
        """The report already took this sale back: nothing changes in it."""
        order = _sent()
        OrderLifecycleService.update_order_status(order, OrderStatus.DELIVERED)
        order = _before_the_column(_came_back(order, 4))

        found = backfill_closed_unpaid(apps)

        assert (found.closed, found.unclear) == ({order.pk: _at(4)}, [])

    def test_one_its_history_does_not_date_stays_where_it_was_reported(self):
        order = _before_the_column(
            _came_back(_sent(), 4),
            status=OrderStatus.REFUNDED,
            status_updated_at=_at(7),
        )
        OrderHistory.objects.filter(order=order).delete()

        backfill_closed_unpaid(apps)

        assert _returns() == {7: D("124.00")}

    def test_one_closed_as_refunded_since_goes_back_to_its_month(self):
        _before_the_column(
            _came_back(_sent(), 4),
            status=OrderStatus.REFUNDED,
            status_updated_at=_at(7),
        )

        backfill_closed_unpaid(apps)

        assert _returns() == {4: D("124.00")}

    def test_a_paid_order_is_not_one(self):
        with FakeStripeRefunds():
            _given_back(_came_back(_sent(GIFT, card=True), 4), 6)
        _sent()

        found = find_closed_unpaid(apps)

        assert (found.closed, found.unclear) == ({}, [])

    def test_a_second_run_finds_nothing(self):
        _before_the_column(_came_back(_sent(), 4))
        backfill_closed_unpaid(apps)

        assert find_closed_unpaid(apps).closed == {}

    def test_a_dry_run_lists_and_writes_nothing(self, monkeypatch):
        order = _given_back(_came_back(_sent(GIFT), 4), 6)
        _before_the_column(order, payment_status=PaymentStatus.REFUNDED)
        # The test's connection is already in a store's schema.
        monkeypatch.setattr(
            "core.management.tenant_mixin.TenantCommandMixin"
            ".require_tenant_scope",
            False,
        )
        monkeypatch.setattr(
            "order.management.commands.backfill_closed_unpaid.Command"
            ".require_tenant_scope",
            False,
        )
        out = StringIO()

        call_command("backfill_closed_unpaid", "--dry-run", stdout=out)

        assert out.getvalue().strip() == (
            "Would stamp 1 orders; 1 were counted as sales again: "
            f"[{order.pk}]; 0 payments back to pending: [], of them "
            "delivered, check the courier's payout: []; "
            "0 unclear, left as they are: []"
        )
        assert _fresh(order).closed_unpaid_at is None

        call_command("backfill_closed_unpaid", stdout=out)

        assert _fresh(order).closed_unpaid_at == _at(4)


class TestAnOrderInTransitAtTheDeploy:
    """Its gift card was given back under the release before, which marked
    the payment refunded although the courier had not collected it."""

    AMOUNTS = (("REFUNDED", "50.00"), ("PARTIALLY_REFUNDED", "20.00"))

    @staticmethod
    def _before(status: str, amount: str) -> Order:
        order = _given_back(_sent(GIFT), 4, amount)
        return _before_the_column(order, payment_status=status)

    @pytest.mark.parametrize(("status", "amount"), AMOUNTS)
    def test_the_payout_is_recorded_again(self, status, amount):
        order = self._before(status, amount)

        found = backfill_closed_unpaid(apps)

        assert (found.reopened, found.delivered) == ([order.pk], [])
        assert (found.closed, found.unclear) == ({}, [])
        order = _fresh(order)
        assert order.payment_status == PaymentStatus.PENDING
        settled = OfflineSettlementService.settle_cod_payment(
            order, amount=eur("74.00"), provider="acs_cod", reference="V-3"
        )
        assert settled is CashSettlement.PAID
        assert _fresh(order).payment_status == PaymentStatus.PARTIALLY_REFUNDED
        assert _turnover() == D("124.00") - D(amount)

    @pytest.mark.parametrize(("status", "amount"), AMOUNTS)
    def test_a_parcel_that_comes_back_closes_unpaid(self, status, amount):
        order = self._before(status, amount)
        backfill_closed_unpaid(apps)

        order = _came_back(order, 5)

        assert order.closed_unpaid_at == _at(5)
        assert _returns() == {4: D(amount), 5: D("124.00") - D(amount)}
        assert _turnover() == D(0)

    def test_a_delivered_one_is_named_for_its_payout(self):
        order = self._before("REFUNDED", "50.00")
        OrderLifecycleService.update_order_status(order, OrderStatus.DELIVERED)

        found = backfill_closed_unpaid(apps)

        assert (found.reopened, found.delivered) == ([order.pk], [order.pk])

    def test_one_marked_paid_is_left_alone(self):
        order = self._before("PARTIALLY_REFUNDED", "20.00")
        Order.objects.filter(pk=order.pk).update(payment_method="acs_cod")

        found = backfill_closed_unpaid(apps)

        assert (found.reopened, found.unclear) == ([], [])
        assert _fresh(order).payment_status == PaymentStatus.PARTIALLY_REFUNDED

    def test_an_online_order_is_named_and_left(self):
        order = self._before("REFUNDED", "50.00")
        Order.objects.filter(pk=order.pk).update(
            pay_way=PayWayFactory.create_online_payment()
        )

        found = backfill_closed_unpaid(apps)

        assert (found.reopened, found.unclear) == ([], [order.pk])
        assert _fresh(order).payment_status == PaymentStatus.REFUNDED


class TestTheMigration(TestCase):
    def test_it_stamps_the_orders_on_the_historical_models(self):
        before = migrate_to(("order", "0139_order_closed_unpaid_at"))
        OldOrder = before.get_model("order", "Order")
        refused = OldOrder.objects.create(
            status="RETURNED",
            payment_status="CANCELED",
            status_updated_at=_at(4),
            amount_due=D("124.00"),
        )
        counted_again = OldOrder.objects.create(
            status="RETURNED",
            payment_status="REFUNDED",
            status_updated_at=_at(5),
            amount_due=D("74.00"),
        )
        before.get_model("order", "RefundAttempt").objects.create(
            order=counted_again,
            kind=RefundAttemptKind.STORED_VALUE,
            status=RefundAttemptStatus.SETTLED,
            amount=D("50.00"),
        )
        in_transit = OldOrder.objects.create(
            status="SHIPPED",
            payment_status="REFUNDED",
            amount_due=D("74.00"),
            pay_way=before.get_model("pay_way", "PayWay").objects.create(
                settlement=PaySettlement.COURIER_CASH
            ),
        )
        before.get_model("order", "RefundAttempt").objects.create(
            order=in_transit,
            kind=RefundAttemptKind.STORED_VALUE,
            status=RefundAttemptStatus.SETTLED,
            amount=D("50.00"),
        )
        paid = OldOrder.objects.create(
            status="COMPLETED",
            payment_status="COMPLETED",
            status_updated_at=_at(5),
            amount_due=D("10.00"),
        )

        after = migrate_to(("order", "0140_backfill_closed_unpaid_at"))

        moments = dict(
            after.get_model("order", "Order").objects.values_list(
                "pk", "closed_unpaid_at"
            )
        )
        assert moments == {
            refused.pk: _at(4),
            counted_again.pk: _at(5),
            in_transit.pk: None,
            paid.pk: None,
        }
        assert (
            after.get_model("order", "Order")
            .objects.get(pk=in_transit.pk)
            .payment_status
            == "PENDING"
        )
        assert RefundAttempt.objects.count() == 2
