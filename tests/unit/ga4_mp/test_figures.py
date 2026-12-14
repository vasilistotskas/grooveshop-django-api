"""GA4 ``purchase`` figures (``src/ga4_mp/figures.py``).

Verifies net-of-VAT discounted unit prices, unit discounts (omitted when
zero), ``value`` equal to the sum of ``price * quantity``, zero-VAT lines,
multi-unit rounding, and the ``ValueError`` when discount snapshots do not
add up.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from djmoney.money import Money

from ga4_mp.figures import purchase_figures
from order.accounting.taxation import ChargeKind
from order.checkout.discounts import DiscountSnapshotMismatch
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.item import OrderItemFactory
from order.factories.order import OrderFactory
from order.models.vat_line import OrderVatLine
from product.factories.product import ProductFactory

pytestmark = pytest.mark.django_db


def _order(*, shipping="0.00", discount="0.00", loyalty="0.00"):
    return OrderFactory(
        num_order_items=0,
        status=OrderStatus.PENDING,
        payment_status=PaymentStatus.PENDING,
        shipping_price=Money(shipping, "EUR"),
        discount_amount=Money(discount, "EUR"),
        loyalty_discount=Money(loyalty, "EUR"),
    )


def test_24_percent_vat_line_with_no_discount():
    order = _order(shipping="5.00")
    item = OrderItemFactory(
        order=order,
        product=ProductFactory(),
        price=Money("124.00", "EUR"),
        quantity=1,
        vat_rate=Decimal("24.0"),
        product_name="Olive oil",
    )
    OrderVatLine.objects.create(
        order=order,
        item=item,
        kind=ChargeKind.GOODS,
        vat_rate=Decimal("24.0"),
        net=Decimal("100.00"),
        vat=Decimal("24.00"),
    )

    figures = purchase_figures(order)

    assert figures == {
        "currency": "EUR",
        "value": 100.0,
        "tax": 24.0,
        "shipping": 5.0,
        "items": [
            {
                "item_id": str(item.product_id),
                "item_name": "Olive oil",
                "quantity": 1,
                "price": 100.0,
            }
        ],
    }
    assert "discount" not in figures["items"][0]


def test_line_with_allocated_discount_reports_net_price_and_unit_discount():
    order = _order(discount="24.80")
    item = OrderItemFactory(
        order=order,
        product=ProductFactory(),
        price=Money("124.00", "EUR"),
        quantity=1,
        vat_rate=Decimal("24.0"),
        discount_allocation=Money("24.80", "EUR"),
        product_name="Honey jar",
    )
    OrderVatLine.objects.create(
        order=order,
        item=item,
        kind=ChargeKind.GOODS,
        vat_rate=Decimal("24.0"),
        net=Decimal("80.00"),
        vat=Decimal("19.20"),
    )

    figures = purchase_figures(order)

    assert figures == {
        "currency": "EUR",
        "value": 80.0,
        "tax": 19.2,
        "shipping": 0.0,
        "items": [
            {
                "item_id": str(item.product_id),
                "item_name": "Honey jar",
                "quantity": 1,
                "price": 80.0,
                "discount": 20.0,
            }
        ],
    }


def test_zero_vat_line_keeps_price_unchanged():
    order = _order()
    item = OrderItemFactory(
        order=order,
        product=ProductFactory(),
        price=Money("50.00", "EUR"),
        quantity=2,
        vat_rate=Decimal("0.0"),
        product_name="Book",
    )

    figures = purchase_figures(order)

    assert figures == {
        "currency": "EUR",
        "value": 100.0,
        "tax": 0.0,
        "shipping": 0.0,
        "items": [
            {
                "item_id": str(item.product_id),
                "item_name": "Book",
                "quantity": 2,
                "price": 50.0,
            }
        ],
    }


def test_multi_unit_line_whose_net_does_not_divide_evenly():
    # Gross 30.00 at 24% VAT -> line net 24.19 (30 / 1.24 = 24.1935...).
    # Unit net = 24.19 / 3 = 8.0633... -> 8.06.
    # value = 8.06 * 3 = 24.18 (equals sum of price * quantity, not 24.19).
    order = _order()
    item = OrderItemFactory(
        order=order,
        product=ProductFactory(),
        price=Money("10.00", "EUR"),
        quantity=3,
        vat_rate=Decimal("24.0"),
        product_name="Soap bar",
    )
    OrderVatLine.objects.create(
        order=order,
        item=item,
        kind=ChargeKind.GOODS,
        vat_rate=Decimal("24.0"),
        net=Decimal("24.19"),
        vat=Decimal("5.81"),
    )

    figures = purchase_figures(order)

    assert figures == {
        "currency": "EUR",
        "value": 24.18,
        "tax": 5.81,
        "shipping": 0.0,
        "items": [
            {
                "item_id": str(item.product_id),
                "item_name": "Soap bar",
                "quantity": 3,
                "price": 8.06,
            }
        ],
    }


def test_order_whose_discount_snapshots_do_not_add_up_raises():
    order = _order(discount="10.00")
    OrderItemFactory(
        order=order,
        product=ProductFactory(),
        price=Money("50.00", "EUR"),
        quantity=1,
        vat_rate=Decimal("24.0"),
        discount_allocation=Money("0.00", "EUR"),
        product_name="Broken snapshot",
    )

    with pytest.raises(DiscountSnapshotMismatch, match="discount snapshots"):
        purchase_figures(order)
