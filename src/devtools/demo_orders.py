"""Fixture orders for the demo store: history, never a sale.

The demo shopper accounts and the reviewer accounts both need orders —
an order list for a prospect to read, and COMPLETED orders that make a
review a verified purchase. Both are written here, so the rule that
keeps them silent lives in one place.

A seeded order must not send a confirmation email, must not move stock
and must not enter the state machine. ``Order.save()`` does all three
through ``post_save`` (``handle_order_post_save`` fires ``order_created``,
which mails the shopper and the merchant, pushes a WebSocket toast and an
agent-gateway event), and so does ``OrderItem.save()``
(``handle_order_item_post_save``). ``bulk_create`` sends no ``post_save``
(Django's documented behaviour), so the rows go in that way and are
backdated afterwards with ``bulk_update``, which writes the ``auto_now``
columns as given.

``bulk_create`` also skips what ``Order.save()`` and checkout derive, and
all of it is written here: ``pay_way_key`` through the model's own
snapshot, the terms the order is placed under
(``Order.snapshot_placement_terms``), ``amount_due`` — what the shopper
owed, as on a real order — the ``shipped_at`` of an order that left the
store (its last status change: a seeded order has no history to read it
from) and the VAT lines the
turnover report reads (``order.vat_snapshot``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db.models import QuerySet
from djmoney.money import Money

from devtools.demo_store import common
from order.checkout.discounts import (
    add_line_discounts,
    order_discount_total,
    spread_by_remaining_value,
)
from order.enum.status import DISPATCHED_STATUSES
from order.exceptions import OrderDeletionError
from order.models.item import OrderItem, product_name_for
from order.models.order import Order
from order.vat_snapshot import write_vat_lines

CENT = Decimal("0.01")

#: The ``Order.metadata`` key of a reviewer's order, written by
#: ``devtools.demo_reviews``; its value is the plan's key for the order.
ORDER_MARKER = "demo_review_seed"


def _removable(orders: QuerySet[Order]) -> QuerySet[Order]:
    """Those of ``orders`` the demo tools may remove: every one in a demo
    store, in any other only the ones carrying their marker."""
    if common.current_tenant_is_demo():
        return orders
    return orders.filter(metadata__has_key=ORDER_MARKER)


def has_orders_to_keep(orders: QuerySet[Order]) -> bool:
    """Whether ``orders`` holds one the demo tools may not remove."""
    return orders.exclude(pk__in=_removable(orders).values("pk")).exists()


def delete_demo_orders(orders: QuerySet[Order]) -> int:
    """Remove the demo tools' orders and their dependent rows.

    All or nothing: one order that has to stay refuses the whole call.
    """
    if has_orders_to_keep(orders):
        raise OrderDeletionError
    # The delete names what it may take, so an order placed since the check
    # stays.
    return QuerySet.delete(_removable(orders))[0]


@dataclass(frozen=True)
class FixtureLine:
    product: Any
    quantity: int
    #: The unit price as the order snapshotted it (VAT-inclusive).
    price: Money
    #: The whole line went back (a REFUNDED order).
    refunded: bool = False


@dataclass
class FixtureOrder:
    #: Column values for ``Order`` (``user``, address, ``status`` …).
    #: Money columns are ``Money``, never a bare number.
    fields: dict[str, Any]
    lines: Sequence[FixtureLine]
    placed_at: datetime
    #: When the order last changed state; defaults to ``placed_at``.
    updated_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def owed(fields: dict[str, Any], lines: Sequence[FixtureLine]) -> Money:
    """What the shopper owes: lines and extras, less every deduction.

    The same sum as ``Order.calculate_order_total_amount``, computed
    from the fixture because the order has no lines to total until
    they are written.
    """
    total = sum(
        (line.price.amount * line.quantity for line in lines), Decimal(0)
    )
    for extra in ("shipping_price", "payment_method_fee"):
        value = fields.get(extra)
        if value is not None:
            total += value.amount
    for deduction in (
        "discount_amount",
        "loyalty_discount",
        "gift_card_amount",
    ):
        value = fields.get(deduction)
        if value is not None and value.amount > 0:
            total -= value.amount
    return Money(max(Decimal(0), total).quantize(CENT), "EUR")


def create_orders(fixtures: Sequence[FixtureOrder]) -> list[Any]:
    """Write the orders and their lines silently, backdated.

    Returns the orders in the order given, each with its primary key.
    """
    if not fixtures:
        return []

    orders = []
    for fixture in fixtures:
        order = Order(**fixture.fields, metadata=fixture.metadata)
        order._snapshot_pay_way_key(order.tracked_in(None))
        order.snapshot_placement_terms()
        orders.append(order)
    created = Order.objects.bulk_create(orders)

    items = []
    for order, fixture in zip(created, fixtures, strict=True):
        for line in fixture.lines:
            items.append(
                OrderItem(
                    order=order,
                    product=line.product,
                    quantity=line.quantity,
                    original_quantity=line.quantity,
                    price=line.price,
                    # ``bulk_create`` skips ``OrderItem.save``, which is
                    # what snapshots the rate, name and SKU for every
                    # other writer.
                    vat_rate=line.product.vat_percent,
                    product_name=product_name_for(
                        line.product, order.language_code
                    ),
                    sku=line.product.sku,
                    is_refunded=line.refunded,
                    refunded_quantity=line.quantity if line.refunded else 0,
                )
            )
        updated_at = fixture.updated_at or fixture.placed_at
        order.amount_due = owed(fixture.fields, fixture.lines)
        order.created_at = fixture.placed_at
        order.updated_at = updated_at
        order.status_updated_at = updated_at
        if order.status in DISPATCHED_STATUSES:
            order.shipped_at = updated_at
    written = OrderItem.objects.bulk_create(items)
    # The discount a fixture order carries lands on its lines, as checkout
    # snapshots it: the tax documents refuse a discounted order without it.
    for order in created:
        lines = [item for item in written if item.order_id == order.pk]
        add_line_discounts(
            lines, spread_by_remaining_value(lines, order_discount_total(order))
        )
    Order.objects.bulk_update(
        created,
        [
            "amount_due",
            "created_at",
            "updated_at",
            "status_updated_at",
            "shipped_at",
        ],
    )
    for order in created:
        write_vat_lines(order)

    placed = {order.pk: order.created_at for order in created}
    for item in written:
        item.created_at = item.updated_at = placed[item.order_id]
    OrderItem.objects.bulk_update(written, ["created_at", "updated_at"])
    return created
