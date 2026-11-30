"""The dispute alert states what the order was worth, as every other
order email does (``calculate_order_total_amount``): its goods less the
discounts, never the figure before them."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.template.loader import render_to_string
from djmoney.money import Money

from order.factories import OrderFactory, OrderItemFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


@pytest.mark.parametrize("name", ["txt", "html"])
def test_the_alert_states_the_amount_owed_not_the_gross(name):
    order = OrderFactory(
        num_order_items=0,
        shipping_price=Money(Decimal("0.00"), "EUR"),
        payment_method_fee=Money(Decimal("0.00"), "EUR"),
        discount_amount=Money(Decimal("12.00"), "EUR"),
    )
    OrderItemFactory(
        order=order, price=Money(Decimal("100.00"), "EUR"), quantity=1
    )

    body = render_to_string(
        f"emails/order/dispute_notification.{name}",
        {"order": order, "lost": False, "chargeback": None},
    )

    assert "88.00" in body
    assert "100.00" not in body
