"""When an order is a purchase for an ad platform
(``OrderQuerySet.with_purchase_time``): the moment ``google_ads_dm`` reports
and the click ID export writes."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.offline_settlement import OfflineSettlementService
from order.payments.service import PaymentSettlementService, SettleResult
from pay_way.enum.settlement import PaySettlement
from tests.utils.orders import pay_way_for, switch_pay_way

pytestmark = pytest.mark.django_db

PLACED = datetime(2026, 3, 4, 10, 0, tzinfo=UTC)
PAID = datetime(2026, 3, 4, 10, 20, tzinfo=UTC)
LATER = datetime(2026, 3, 9, 8, 0, tzinfo=UTC)
DUE = Money("41.50", "EUR")


def _order(settlement, **fields):
    order = OrderFactory(
        num_order_items=0,
        pay_way=pay_way_for(settlement),
        **{
            "status": OrderStatus.PENDING,
            "payment_status": PaymentStatus.PENDING,
            "amount_due": DUE,
            "shipping_price": DUE,
            "payment_method_fee": Money(0, "EUR"),
            **fields,
        },
    )
    Order.objects.filter(pk=order.pk).update(created_at=PLACED)
    return order


def _update(order, payment_status, moment):
    record = OrderHistory.log_payment_update(
        order=order,
        previous_value={"payment_status": PaymentStatus.PENDING},
        new_value={"payment_status": payment_status},
    )
    OrderHistory.objects.filter(pk=record.pk).update(created_at=moment)


def _purchase_time(order):
    return Order.objects.with_purchase_time().get(pk=order.pk).purchase_time


@pytest.mark.parametrize(
    "settlement",
    [s for s in PaySettlement if s != PaySettlement.ONLINE],
)
def test_an_order_placed_offline_is_one_when_placed(settlement):
    order = _order(settlement)
    _update(order, PaymentStatus.COMPLETED, LATER)

    assert _purchase_time(order) == PLACED


def test_an_unpaid_online_order_is_none():
    order = _order(PaySettlement.ONLINE)
    _update(order, PaymentStatus.FAILED, PAID)

    assert _purchase_time(order) is None


def test_an_online_order_is_one_when_first_paid():
    order = _order(PaySettlement.ONLINE)
    _update(order, PaymentStatus.COMPLETED, LATER)
    _update(order, PaymentStatus.COMPLETED, PAID)

    assert _purchase_time(order) == PAID


def test_a_later_cancel_and_refund_do_not_undo_it():
    order = _order(PaySettlement.ONLINE)
    _update(order, PaymentStatus.COMPLETED, PAID)
    Order.objects.filter(pk=order.pk).update(
        status=OrderStatus.CANCELED, payment_status=PaymentStatus.REFUNDED
    )

    assert _purchase_time(order) == PAID


@pytest.mark.parametrize(
    ("payment_status", "expected"),
    [(PaymentStatus.COMPLETED, PLACED), (PaymentStatus.PENDING, None)],
)
def test_an_online_order_covered_in_full_was_paid_as_it_was_placed(
    payment_status, expected
):
    order = _order(
        PaySettlement.ONLINE,
        amount_due=Money(0, "EUR"),
        payment_status=payment_status,
    )

    assert _purchase_time(order) == expected


def test_a_payment_its_provider_confirmed_pays_an_online_order():
    order = _order(PaySettlement.ONLINE)
    before = timezone.now()

    result = PaymentSettlementService.settle_paid(
        order,
        provider_code="stripe",
        payment_method="stripe",
        payment_id="pi_1221",
        captured=DUE,
        cart=None,
        history_details={},
        metadata={},
    )

    assert result == SettleResult.APPLIED
    assert before <= _purchase_time(order) <= timezone.now()


def test_a_confirmed_transfer_is_the_payment_of_an_order_placed_online():
    order = _order(PaySettlement.ONLINE)
    switch_pay_way(order, PaySettlement.OFFLINE_TRANSFER)
    before = timezone.now()

    OfflineSettlementService.confirm_offline_payment(
        order, amount=DUE, reference="RF-1", courier="", confirmed_by="staff"
    )

    assert before <= _purchase_time(order) <= timezone.now()


def test_cash_a_courier_collected_pays_an_order_placed_online():
    order = _order(PaySettlement.ONLINE)
    switch_pay_way(order, PaySettlement.COURIER_CASH)

    OfflineSettlementService.settle_cod_payment(
        order, amount=DUE, provider="acs_cod", reference="7000000001"
    )

    collection = PaymentTransaction.objects.get(order=order)
    assert _purchase_time(order) == collection.created_at
