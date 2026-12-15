"""The GA4 ``purchase`` figures of an order, computed once for both the
server-side Measurement Protocol payload (``ga4_mp.services``) and the
order detail API's ``analyticsPurchase`` for the storefront's browser tag
(``order.serializers.order_detail``).

Follows Google's GA4 ``purchase`` reference:

* ``price`` is net of VAT and after the line's snapshotted discount;
* ``discount`` is the unit net reduction, present only when above zero;
* ``value`` is the sum of ``price * quantity`` across the items (to the
  cent), excluding ``shipping`` and ``tax``;
* every figure is net of VAT and all VAT is in ``tax``
  (``order.vat_total``: goods, shipping and payment fee), so ``shipping``
  is ``order.shipping_net``.

The payment-method fee is neither goods nor shipping, and GA4 has no
parameter for it: its net is not reported, its VAT is inside ``tax``.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, NotRequired, TypedDict

from order.accounting.taxation import split_gross
from order.checkout.discounts import CENT, discounted_line_gross
lazy from order.models.order import Order

#: Google: "Parameter values must be 100 characters or fewer" (standard
#: property). The only free text in a purchase is an item's name.
PARAM_VALUE_MAX_LENGTH = 100


class PurchaseItemFigures(TypedDict):
    item_id: str
    item_name: str
    quantity: int
    price: float
    discount: NotRequired[float]


class PurchaseFigures(TypedDict):
    currency: str
    value: float
    tax: float
    shipping: float
    items: list[PurchaseItemFigures]


def _amount(value: Any) -> float:
    return float(value.amount if value is not None else Decimal(0))


def purchase_figures(order: Order) -> PurchaseFigures:
    """Compute the GA4 ``purchase`` figures for *order* (items prefetched).

    A line's discounted gross comes from ``discounted_line_gross`` and its
    net from ``split_gross`` at the line's snapshotted ``vat_rate``. Unit
    ``price`` is the line net divided by ``quantity`` rounded half-up to
    the cent; unit ``discount`` is the undiscounted unit net minus ``price``
    when positive. ``value`` is the sum of ``price * quantity`` across all
    items so the event value always equals its items.

    Raises ``DiscountSnapshotMismatch`` (from ``discounted_line_gross``) when the order's
    line discount snapshots do not add up to the order's discount.
    """
    items = list(order.items.all())
    gross_by_pk = discounted_line_gross(order, items)

    value = Decimal(0)
    line_items: list[PurchaseItemFigures] = []
    for item in items:
        qty = Decimal(item.quantity)
        discounted_net, _ = split_gross(gross_by_pk[item.pk], item.vat_rate)
        unit_price = (discounted_net / qty).quantize(
            CENT, rounding=ROUND_HALF_UP
        )

        undiscounted_gross = Decimal(item.price.amount) * qty
        undiscounted_net, _ = split_gross(undiscounted_gross, item.vat_rate)
        undiscounted_unit = (undiscounted_net / qty).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        unit_discount = undiscounted_unit - unit_price

        entry: PurchaseItemFigures = {
            "item_id": str(item.product_id),
            "item_name": item.product_name[:PARAM_VALUE_MAX_LENGTH],
            "quantity": item.quantity,
            "price": float(unit_price),
        }
        if unit_discount > 0:
            entry["discount"] = float(unit_discount)
        line_items.append(entry)
        value += unit_price * qty

    return {
        "currency": order.total_price_items.currency.code.upper(),
        "value": float(value.quantize(CENT, rounding=ROUND_HALF_UP)),
        "tax": _amount(order.vat_total),
        "shipping": _amount(order.shipping_net),
        "items": line_items,
    }
