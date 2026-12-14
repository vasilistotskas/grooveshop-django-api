"""Orders in the states the withdrawal function cares about."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.item import OrderItemFactory
from order.models import Order, OrderHistory
from product.factories.product import ProductFactory
from tests.utils.orders import courier_cash_order


def withdrawal_order(*quantities: int, **fields) -> Order:
    """A paid cash-on-delivery order, shipped, with one line of 10.00 per
    unit for each of *quantities*."""
    fields.setdefault("status", OrderStatus.SHIPPED)
    fields.setdefault("payment_status", PaymentStatus.COMPLETED)
    order = courier_cash_order(**fields)
    for quantity in quantities:
        OrderItemFactory(
            order=order,
            product=ProductFactory(),
            price=Money("10.00", "EUR"),
            quantity=quantity,
        )
    total = Money(Decimal("10.00") * sum(quantities), "EUR")
    Order.objects.filter(pk=order.pk).update(
        shipping_price=Money("0.00", "EUR"),
        payment_method_fee=Money("0.00", "EUR"),
        amount_due=total,
    )
    order.refresh_from_db()
    return order


def delivered(order: Order, days_ago: int, at: time = time(12, 0)) -> None:
    """The order's history says it was delivered *days_ago* days ago."""
    moment = timezone.make_aware(
        datetime.combine(timezone.localdate() - timedelta(days=days_ago), at)
    )
    row = OrderHistory.log_status_change(
        order, OrderStatus.SHIPPED, OrderStatus.DELIVERED
    )
    OrderHistory.objects.filter(pk=row.pk).update(created_at=moment)


@pytest.fixture
def a_plain_wednesday(monkeypatch):
    """Today is Wednesday 18 Nov 2026, three weeks clear of any Greek public
    holiday, so a deadline counted from it moves only for a weekend."""
    moment = timezone.make_aware(datetime(2026, 11, 18, 12, 0))
    monkeypatch.setattr(timezone, "now", lambda: moment)
