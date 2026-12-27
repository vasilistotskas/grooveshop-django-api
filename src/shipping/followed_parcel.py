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
from shipping.enum import ParcelOutcome
from shipping.services import ShippingService


def order_follows(shipment: Any) -> bool:
    """Whether the order of *shipment*, read under its lock, follows the
    parcel of *shipment*: its number is one of the shipment's, or it has none
    to follow."""
    number = parcel_number(shipment.order)
    return not number or number in ShippingService.parcel_numbers(shipment)


def followed_parcel_outcome_q(*outcomes: ParcelOutcome) -> Q:
    """Orders for which a courier reports one of *outcomes* of the parcel they
    follow (:func:`order_follows`), as a ``Q`` on ``Order``."""
    return (
        _has_a_number_q()
        & ShippingService.any_parcel_outcome_q(*outcomes, under_its_number=True)
    ) | (
        ~_has_a_number_q()
        & ShippingService.any_parcel_outcome_q(
            *outcomes, under_its_number=False
        )
    )


def followed_parcel_outcome(order: Any) -> ParcelOutcome | None:
    """How its courier says the parcel that *order* follows stands, as stored:
    :func:`followed_parcel_outcome_q` for one order; ``None`` while it has not
    said, or none reports on it."""
    outcome = (
        type(order)
        .objects.filter(pk=order.pk)
        .values_list(
            ShippingService.outcome_case(followed_parcel_outcome_q), flat=True
        )
        .get()
    )
    return None if outcome is None else ParcelOutcome(outcome)


def follows_another_parcel_q() -> Q:
    """Orders for which a courier holds a parcel that they do not follow
    (:func:`order_follows`), as a ``Q`` on ``Order``."""
    return _has_a_number_q() & ShippingService.holds_another_parcel_q()


def own_parcel_replaced_q() -> Q:
    """Orders that follow another parcel than their own, the one their receipt
    declares (``ShippingService.parcel_outcome``), as a ``Q`` on ``Order``:
    their status says nothing of where that one ended."""
    return _has_a_number_q() & ShippingService.own_parcel_has_another_number_q()


def _has_a_number_q() -> Q:
    """``order.couriers.parcel_number`` as a ``Q`` on ``Order``."""
    return ~Q(tracking_number="") & ~ShippingService.canceled_number_q()
