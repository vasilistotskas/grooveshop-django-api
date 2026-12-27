"""Whether a courier may be asked for an order's voucher or parcel.

The one rule for every request, whoever makes it and whichever courier gets
it. An order whose parcel goes some other way gets none: the voucher's number
would take the place of the one its customer follows.

* **By itself** (the task of a new order, its retry, a held request, a
  payment): :func:`requested_by_itself`, for an order that is not shipped yet
  and has no tracking number of another parcel.
* **By staff** (a button of the admin): :func:`requested_by_staff`, also for
  an order that is SHIPPED and has no number that can be followed, because
  nothing takes an order back from SHIPPED. Only once they said that the parcel
  is still here (:class:`shipping.admin_forms.VoucherRequestForm`), which is
  kept on the shipment (:data:`PARCEL_HERE_KEY`) for the task that asks.

Each carrier asks :func:`may_request` under the order's lock, where it claims
the request (``AcsVoucherMinting.create_voucher_for_order``,
``BoxNowShipmentCreation.create_shipment_for_order``). It is about a new
request: one that may have reached the courier already is settled as for any
order (``VoucherState.REQUESTED``, ``UNKNOWN``).
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from order.couriers import parcel_number
from order.enum.status import DISPATCHED_STATUSES, OrderStatus
from order.models.order import Order
from shipping.interfaces import shipment_relations
from shipping.services import ShippingService

#: Stamped in the metadata of a shipment when staff ask for its voucher and say
#: that the parcel of the shipped order is still here. It goes with the request:
#: once a voucher comes, another number is written, or none is requested after
#: all.
PARCEL_HERE_KEY = "parcel_here_at"

HAS_ANOTHER_NUMBER = _(
    "The order already has a tracking number, so no voucher is requested for "
    "it. If that number is wrong and the parcel is still here, clear the number "
    "on the order, then ask for the voucher on the order's courier shipment."
)
SHIPPED_WITHOUT_A_NUMBER = _(
    "The order is marked as shipped and has no tracking number to follow, so "
    "its voucher is not requested automatically. If the parcel is still here, "
    "ask for the voucher on the order's courier shipment."
)
ALREADY_ARRIVED = _(
    "The order has gone past shipping, so no voucher is requested for it. If "
    "the courier holds one that is not used, cancel it there."
)
#: Said before an order is shipped (:func:`drops_a_request`).
REQUEST_WILL_BE_DROPPED = _(
    "The order has no voucher from its courier yet, and none is requested once "
    "it is shipped. If the parcel goes with that courier, wait for the voucher "
    "first."
)


def _can_still_be_sent(order: Order) -> bool:
    """Not shipped yet, or shipped and nothing more said of its parcel."""
    return (
        order.status == OrderStatus.SHIPPED
        or order.status not in DISPATCHED_STATUSES
    )


def requested_by_itself(order: Order) -> bool:
    return order.status not in DISPATCHED_STATUSES and not parcel_number(order)


def requested_by_staff(order: Order) -> bool:
    return _can_still_be_sent(order) and not parcel_number(order)


def asks_if_the_parcel_is_here(order: Order) -> bool:
    """Whether staff's request for *order* needs their word on its parcel."""
    return order.status == OrderStatus.SHIPPED and requested_by_staff(order)


def may_request(shipment: Any) -> bool:
    """Whether a voucher may be requested now for *shipment*, which the caller
    holds locked with its order."""
    if PARCEL_HERE_KEY in shipment.metadata:
        return requested_by_staff(shipment.order)
    return requested_by_itself(shipment.order)


def why_not_requested(order: Order) -> StrOrPromise:
    """What staff are told where a voucher of *order* is not requested."""
    if not _can_still_be_sent(order):
        return ALREADY_ARRIVED
    if parcel_number(order):
        return HAS_ANOTHER_NUMBER
    return SHIPPED_WITHOUT_A_NUMBER


def staff_refusal(order: Order, *, parcel_here: bool) -> StrOrPromise | None:
    """Why staff's request for the voucher of *order*, which the caller holds
    locked, is refused, or ``None``. *parcel_here*: their word on its parcel."""
    if not requested_by_staff(order) or (
        asks_if_the_parcel_is_here(order) and not parcel_here
    ):
        return why_not_requested(order)
    return None


def keep_parcel_here(shipment: Any) -> None:
    """Keep staff's word on the parcel of *shipment*, held locked with its
    order, for the task that asks; the last step of a request that
    :func:`staff_refusal` let through, so none is kept of one that is not made
    after all. The row is read again: a reset may have written it since."""
    if asks_if_the_parcel_is_here(shipment.order):
        shipment.refresh_from_db(fields=["metadata"])
        shipment.metadata = {
            **shipment.metadata,
            PARCEL_HERE_KEY: timezone.now().isoformat(),
        }
        shipment.save(update_fields=["metadata", "updated_at"])


def without_parcel_here(metadata: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metadata.items() if k != PARCEL_HERE_KEY}


def drop_parcel_here(shipment: Any) -> None:
    """End staff's word on the parcel of *shipment*, held locked: its request
    is not made after all."""
    if PARCEL_HERE_KEY in shipment.metadata:
        shipment.metadata = without_parcel_here(shipment.metadata)
        shipment.save(update_fields=["metadata", "updated_at"])


def end_parcel_here(order: Order) -> None:
    """End staff's word on the parcel of *order* once another number is written
    on it: the parcel goes some other way, whether or not a task still runs."""
    if not parcel_number(order):
        return
    with transaction.atomic():
        for relation in shipment_relations():
            shipments = Order._meta.get_field(relation).related_model
            assert shipments is not None
            for shipment in shipments._base_manager.select_for_update().filter(
                order_id=order.pk, metadata__has_key=PARCEL_HERE_KEY
            ):
                drop_parcel_here(shipment)


def may_request_q() -> Q:
    """:func:`may_request` as a ``Q`` on a carrier's shipment."""
    without_a_parcel = Order._base_manager.filter(
        Q(tracking_number="") | ShippingService.canceled_number_q(),
        pk=OuterRef("order_id"),
    )
    return (
        ~Q(order__status__in=DISPATCHED_STATUSES)
        | Q(
            order__status=OrderStatus.SHIPPED,
            metadata__has_key=PARCEL_HERE_KEY,
        )
    ) & Q(Exists(without_a_parcel))


def voucher_notice(shipment: Any) -> StrOrPromise:
    """What a shipment's page says while it has no voucher and none is
    requested; "-" otherwise."""
    if ShippingService.shipment_has_live_voucher(shipment) or may_request(
        shipment
    ):
        return "-"
    return why_not_requested(shipment.order)


def drops_a_request(order: Order) -> bool:
    """Whether shipping *order* now ends a request for its voucher that is
    still to be made."""
    return requested_by_itself(order) and ShippingService.awaits_voucher(order)


def remedy_with_a_button(
    order_id: int,
    by_button: StrOrPromise,
    *,
    anyway: StrOrPromise | None = None,
) -> StrOrPromise:
    """What staff do next where *by_button* names the button that requests a
    voucher: that, unless the button would request nothing for the order. Then
    *anyway*, what is theirs to do all the same, and why none is requested.

    The order as stored now, after the courier was asked: it may have been
    shipped meanwhile, or deleted, and the failure is reported all the same."""
    order = Order._base_manager.get(pk=order_id)
    if requested_by_staff(order):
        return by_button
    why = why_not_requested(order)
    return format_lazy("{} {}", anyway, why) if anyway else why
