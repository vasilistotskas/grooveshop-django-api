"""Which parcel an order follows: whose reports move it, and whose end its
status tells.

It follows the parcel its number names, or, with no number to follow
(``order.couriers.parcel_number``), the one its shipment holds. The order says
nothing of a parcel it does not follow: only that parcel's courier does.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q

from order.couriers import parcel_number
from order.models.order import Order
from shipping.services import ShippingService


def order_follows(shipment: Any) -> bool:
    """Whether the order of *shipment*, read under its lock, follows the
    parcel of *shipment*: its number is one of the shipment's, or it has none
    to follow. A deleted order follows none: it has no page, for staff or for
    its customer."""
    if shipment.order.is_deleted:
        return False
    number = parcel_number(shipment.order)
    return not number or number in ShippingService.parcel_numbers(shipment)


def follows_another_parcel(order: Order) -> bool:
    """Whether a courier holds a parcel of *order* that the order does not
    follow (:func:`order_follows`): another one was sent in its place."""
    number = parcel_number(order)
    return bool(number) and ShippingService.holds_another_parcel(order, number)


def follows_another_parcel_q() -> Q:
    """:func:`follows_another_parcel` as a ``Q`` on ``Order``."""
    return (
        ~Q(tracking_number="")
        & ~ShippingService.canceled_number_q()
        & ShippingService.holds_another_parcel_q()
    )
