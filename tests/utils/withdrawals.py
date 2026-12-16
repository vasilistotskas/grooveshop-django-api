"""Orders in the states the withdrawal function cares about."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import stripe
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.factories import OrderFactory, PaymentTransactionFactory
from order.factories.item import OrderItemFactory
from order.models import Order, OrderHistory, OrderWithdrawal
from order.models.refund_attempt import RefundAttempt
from order.refunds.service import RefundService
from order.withdrawals.service import WithdrawalService
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from tests.utils.orders import courier_cash_order
from tests.utils.stripe_refunds import FakeStripeRefunds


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


def stripe_withdrawal_order(*quantities: int, charges: int = 1) -> Order:
    """A shipped order paid online through Stripe, with one line of 10.00
    per unit for each of *quantities*. The payment is *charges* equal
    charges, so a refund can be split over several shares."""
    reference = f"pi_withdrawal_{uuid4().hex}"
    order = OrderFactory(
        num_order_items=0,
        status=OrderStatus.SHIPPED,
        payment_status=PaymentStatus.COMPLETED,
        pay_way=PayWayFactory.create_online_payment("stripe"),
        payment_id=f"{reference}_0",
        payment_method="stripe",
    )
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
        gift_card_amount=Money("0.00", "EUR"),
    )
    for index in range(charges):
        PaymentTransactionFactory(
            order=order,
            provider="stripe",
            amount=total / charges,
            provider_reference=f"{reference}_{index}",
        )
    return Order.objects.get(pk=order.pk)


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


def accepted_statement(order: Order, *lines: tuple) -> OrderWithdrawal:
    """An accepted withdrawal statement of *order* for each
    ``(order line, units)`` of *lines*."""
    withdrawal = WithdrawalService.submit(
        order,
        key=uuid4(),
        full_name="Maria Papadopoulou",
        lines=[(item.pk, units) for item, units in lines],
    )
    WithdrawalService.accept(withdrawal)
    return withdrawal


def delivered_to_the_customer(order: Order) -> Order:
    """*order* as it is once its goods are delivered, the status in which
    staff handle a return (``RETURN_HANDLING_STATUSES``)."""
    Order.objects.filter(pk=order.pk).update(status=OrderStatus.DELIVERED)
    order.refresh_from_db()
    return order


def open_units(order: Order) -> dict[int, int]:
    """Order line pk to the units a customer can still withdraw from."""
    eligibility = WithdrawalService.eligibility(order)
    if eligibility is None:
        return {}
    return {line.item.pk: line.quantity for line in eligibility.lines}


def pending_refund(order: Order, item, units: int, **kwargs) -> RefundAttempt:
    """A refund whose outcome is unknown: its attempt stays PENDING."""
    with FakeStripeRefunds(fail_with=stripe.APIConnectionError("drop")):
        RefundService.refund_order(order, lines=[(item, units)], **kwargs)
    return RefundAttempt.objects.filter(order=order).latest("pk")
