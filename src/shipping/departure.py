"""An order whose parcel already left: no courier is asked for another.

The one rule for every request for a voucher or a parcel, whoever makes it (the
task of a new order, its retry, a held request, a button of the admin) and
whichever courier gets it. Each carrier asks it under the order's lock, where
it claims the request (``AcsVoucherMinting.create_voucher_for_order``,
``BoxNowShipmentCreation.create_shipment_for_order``).

It is about a new request. One that may have reached the courier already is
settled as for any order: its voucher is the order's when it comes, as the
"Ship" dialog says (``VoucherState.REQUESTED``, ``UNKNOWN``).
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from order.enum.status import DISPATCHED_STATUSES, OrderStatus
from order.models.order import Order
from shipping.services import ShippingService

#: What staff are told where a voucher would have been requested.
NO_VOUCHER_AFTER_LEAVING = _(
    "The order has already shipped, so no new voucher is requested for it. If "
    "the courier holds one that is not used, cancel it there. If the parcel has "
    "not left, make its voucher at the courier and write the number on the "
    "order."
)


def has_left(order: Order) -> bool:
    """Whether the parcel of *order* left the store.

    Not when the order is shipped under a voucher that was canceled since: no
    parcel travels under that number, and a new voucher is how it gets one."""
    if order.status not in DISPATCHED_STATUSES:
        return False
    return (
        order.status != OrderStatus.SHIPPED
        or not ShippingService.is_canceled_number(
            order, order.tracking_number, order.shipping_carrier
        )
    )


def shipped_or_past_it_q(prefix: str = "") -> Q:
    """The orders :func:`has_left` is about, as a ``Q``; ``prefix`` reaches the
    order from a related model (``"order__"``). A shipped order whose voucher
    was canceled is among them: which numbers were is in no column."""
    return Q(**{f"{prefix}status__in": DISPATCHED_STATUSES})


def voucher_notice(shipment: Any) -> StrOrPromise:
    """What a shipment's page says while it has no voucher and none is
    requested, because its order left (:func:`has_left`); "-" otherwise."""
    if ShippingService.shipment_has_live_voucher(shipment) or not has_left(
        shipment.order
    ):
        return "-"
    return NO_VOUCHER_AFTER_LEAVING
