"""What may change on an order that is already placed.

The one place for the rules, called by every path that writes a placed
order's data: the API's ``OrderWriteSerializer``, the admin's change form
(through ``Order.clean()``) and ``order.lifecycle.tracking``. A new write path
calls these functions; it does not copy a rule. Each takes the order as stored
and the values a write proposes, and answers the fields it refuses with a
message each, none when the write is allowed.

- :func:`locked_field_errors`: the delivery address and the carrier. The
  country and region are never changed (the shipping cost and the VAT were
  priced for them); the rest of the address, the carrier and the delivery
  method are locked for everyone from the moment the order has a courier
  voucher that nobody canceled, or a request for one in flight.
- :func:`shipment_destination_errors`: the same lock for the destination
  fields of the carrier's shipment (its station or locker), which the
  shipment's own admin forms can write.
- :func:`pickup_point_address_errors`: the delivery address of a pickup-point
  order is its point's; the API refuses a write over it.
- :func:`tracking_refusal`: the courier and the tracking number that somebody
  writes are of the parcel that is sent, never of a canceled voucher nor
  another parcel's while a voucher can be canceled or is asked for.
- :func:`deletion_refusal`: an order whose courier has a voucher of it, or may
  issue one, is not deleted.
- :func:`document_errors`: the invoice or the receipt (the buyer's tax
  identity and billing address) stays what checkout accepts.

Judged only against what a write changes, so an old order whose data
predates a rule can still be saved for an unrelated reason.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
lazy from django_stubs_ext import StrOrPromise

from order.checkout.billing import InvoiceDetailsRefused, invoice_details
from order.enum.document_type import OrderDocumentTypeEnum
from order.models.order import Order
from shipping.enum import ShippingKind, VoucherState
from shipping.interfaces import get_provider
from shipping.services import LiveVoucher, ShippingService

#: The error code of a refusal to change a field of a placed order.
ORDER_FIELD_LOCKED = "order_field_locked"
#: The codes of :func:`tracking_refusal`.
CANCELED_VOUCHER_NUMBER = "canceled_voucher_number"
ORDER_HAS_VOUCHER = "order_has_voucher"

#: Who delivers and how: with the address, what a courier voucher locks.
#: Changing the carrier would also hide the voucher from the paths that
#: find the order's shipment through its provider (the voucher cancel).
CARRIER_FIELDS = ("shipping_provider", "shipping_kind")
#: Every field of the delivery a courier voucher locks, and the priced
#: ones, which never change.
DELIVERY_FIELDS = (
    *Order.PRICED_ADDRESS_FIELDS,
    *Order.SHIPPING_ADDRESS_FIELDS,
    *CARRIER_FIELDS,
)
#: What decides whether an order is an invoice or a receipt.
DOCUMENT_FIELDS = ("document_type", *Order.BILLING_FIELDS)

#: The parcel's number and the courier it is of.
TRACKING_FIELDS = ("tracking_number", "shipping_carrier")

type Errors = dict[str, list[StrOrPromise]]


def _changed(
    order: Order, proposed: Mapping[str, Any], fields: tuple[str, ...]
) -> list[str]:
    """The ``fields`` *proposed* sets to a value *order* lacks."""
    return [
        field
        for field in fields
        if field in proposed and proposed[field] != getattr(order, field)
    ]


def locked_field_errors(order: Order, proposed: Mapping[str, Any]) -> Errors:
    """The delivery fields *proposed* changes that *order* no longer lets
    anyone change.

    The country and the region, always: the shipping cost and the VAT were
    stamped on the order for them, and an online order was charged for them.
    Every other delivery-address field, the carrier and the delivery method
    once the order has a courier voucher or a request for one in flight
    (``ShippingService.has_live_voucher``, any carrier, at any status): the
    voucher carries the address as it was when it was requested and the
    carrier is not told of a later edit, and neither is the receipt issued
    with movement indication. The way out is to cancel the voucher, which
    releases the lock, or to ask the courier.
    """
    changed = _changed(order, proposed, DELIVERY_FIELDS)
    errors: Errors = {
        field: [PRICED_ADDRESS_LOCKED]
        for field in changed
        if field in Order.PRICED_ADDRESS_FIELDS
    }
    rest = [field for field in changed if field not in errors]
    if rest and ShippingService.has_live_voucher(order):
        errors.update({field: [VOUCHER_DELIVERY_LOCKED] for field in rest})
    return errors


def shipment_destination_errors(
    order: Order, changed: Collection[str]
) -> Errors:
    """The *changed* fields of the order's carrier shipment that say where
    it delivers to (a station, a locker) and that a courier voucher locks
    like the order's own address: the carrier delivers where the voucher
    was requested, and ``ShippingService.delivery_address`` reads these
    fields."""
    if changed and ShippingService.has_live_voucher(order):
        return {field: [VOUCHER_DELIVERY_LOCKED] for field in changed}
    return {}


@dataclass(frozen=True, slots=True)
class TrackingRefusal:
    code: str
    message: StrOrPromise


def voucher_keeping_its_number(order: Order) -> LiveVoucher | None:
    """The live voucher that lets no other parcel's number on *order*, or
    ``None``: a request that may have reached the courier, whose late answer
    would write its number over another, or a voucher that can still be
    canceled, which is how the parcel goes another way. One that cannot (its
    parcel is on a pickup list, lost, on its way back) stays the courier's,
    while another parcel may be sent in its place."""
    return next(
        (
            live
            for live in ShippingService.live_vouchers(order)
            if live.voucher.state is not VoucherState.ISSUED
            or get_provider(live.carrier).can_cancel_shipment(live.shipment)
        ),
        None,
    )


def tracking_refusal(
    order: Order, number: str, courier: str
) -> TrackingRefusal | None:
    """Why *number* of *courier* is not written on *order*, or ``None``.

    Not the number of a voucher that was canceled: no parcel travels under it.
    And, while a voucher keeps others off (:func:`voucher_keeping_its_number`),
    none but that voucher's own. A request has no number yet, so nothing may be
    written, only cleared. A voucher past canceling lets another number take
    its place, never none: the courier has a parcel of the order.

    Judged for an order the caller holds locked: a request is claimed under
    the same lock, so one of the two always sees the other."""
    if ShippingService.is_canceled_number(order, number, courier):
        return TrackingRefusal(CANCELED_VOUCHER_NUMBER, CANCELED_NUMBER)
    keeping = voucher_keeping_its_number(order)
    if keeping is None and not number:
        live = next(iter(ShippingService.live_vouchers(order)), None)
        if live is None:
            return None
        return TrackingRefusal(
            ORDER_HAS_VOUCHER,
            format_lazy(NUMBER_MISSING, number=live.voucher.number),
        )
    if keeping is None or (
        number == keeping.voucher.number
        and (
            not number
            or ShippingService.names_carrier(
                courier, get_provider(keeping.carrier)
            )
        )
    ):
        return None
    return TrackingRefusal(
        ORDER_HAS_VOUCHER, HAS_VOUCHER[keeping.voucher.state]
    )


def deletion_refusal(order: Order) -> StrOrPromise | None:
    """Why *order* is not deleted, or ``None``: what locks its delivery
    (``ShippingService.has_live_voucher``), on any carrier's shipment.

    A deleted order has no page: nobody would see the voucher that comes, or
    is there, and the courier charges for it, delivers its parcel and owes the
    store the cash it collected. So the voucher is canceled first, a request
    is waited for or settled, and an order whose parcel the courier has stays.

    Judged for an order the caller holds locked, as :func:`tracking_refusal`.
    """
    live = next(iter(ShippingService.live_vouchers(order)), None)
    if live is None:
        return None
    if live.voucher.state is VoucherState.ISSUED and not get_provider(
        live.carrier
    ).can_cancel_shipment(live.shipment):
        return PARCEL_KEEPS_THE_ORDER
    return VOUCHER_KEEPS_THE_ORDER[live.voucher.state]


def _tracking_errors(
    stored: Order, candidate: Order
) -> dict[str, list[ValidationError]]:
    changed = _changed(
        stored,
        {field: getattr(candidate, field) for field in TRACKING_FIELDS},
        TRACKING_FIELDS,
    )
    if not changed:
        return {}
    refusal = tracking_refusal(
        stored, candidate.tracking_number, candidate.shipping_carrier
    )
    if refusal is None:
        return {}
    return {changed[0]: [ValidationError(refusal.message, code=refusal.code)]}


def pickup_point_address_errors(
    order: Order, proposed: Mapping[str, Any]
) -> Errors:
    """The delivery-address fields *proposed* changes on a pickup-point
    order, whose address is its point's, from the carrier's catalogue
    (``OrderCreateFromCartSerializer._deliver_to_pickup_point``): a street,
    a floor or a line 2 written over it would reach the courier's voucher.
    A change of point is staff work, in the admin."""
    if order.shipping_kind != ShippingKind.PICKUP_POINT:
        return {}
    return {
        field: [PICKUP_POINT_ADDRESS_LOCKED]
        for field in _changed(order, proposed, Order.SHIPPING_ADDRESS_FIELDS)
    }


def delivery_errors(order: Order, proposed: Mapping[str, Any]) -> Errors:
    """What the API refuses of the delivery fields *proposed* changes: what
    :func:`locked_field_errors` locks, and, over it, a pickup-point order's
    own reason (:func:`pickup_point_address_errors`), which applies with or
    without a voucher. The one precedence for a value sent and for one sent
    blank."""
    errors = locked_field_errors(order, proposed)
    errors.update(pickup_point_address_errors(order, proposed))
    return errors


def document_errors(
    order: Order, proposed: Mapping[str, Any]
) -> tuple[Errors, dict[str, str]]:
    """What *proposed* makes of the order's document that checkout would
    refuse, and the billing values to store when it accepts it.

    An invoice passes the rule checkout applies after its feature gate
    (``order.checkout.billing.invoice_details``): a valid ΑΦΜ, the company,
    the tax office and the activity, and a billing address named in full or
    copied from the delivery address (a pickup-point order, whose delivery
    address is not the company's, names it). A receipt carries none of it.

    Judged when *proposed* changes the document type or a billing field;
    otherwise there is nothing to judge or to store.
    """
    if not _changed(order, proposed, DOCUMENT_FIELDS):
        return {}, {}
    values = {
        field: proposed.get(field, getattr(order, field))
        for field in (*DOCUMENT_FIELDS, *Order.SHIPPING_ADDRESS_FIELDS)
    }
    if values["document_type"] == OrderDocumentTypeEnum.INVOICE:
        pickup = (
            proposed.get("shipping_kind", order.shipping_kind)
            == ShippingKind.PICKUP_POINT
        )
        try:
            return {}, invoice_details(values, pickup=pickup)
        except InvoiceDetailsRefused as refusal:
            return {
                field: [message] for field, message in refusal.errors.items()
            }, {}
    return {
        field: [RECEIPT_CARRIES_NO_IDENTITY]
        for field in Order.BILLING_FIELDS
        if values[field]
    }, {}


def model_errors(candidate: Order) -> dict[str, list[ValidationError]]:
    """The rules above for a form's *candidate* order (``Order.clean()``):
    its fields as the form set them, against the row as stored. An order
    not saved yet is not judged. An invoice that passes is given the
    billing values checkout would store (the ΑΦΜ without its prefix, the
    delivery address where no billing address is named)."""
    if candidate.pk is None:
        return {}
    stored = (
        type(candidate)
        ._base_manager.select_related("country", "region", "shipping_provider")
        .get(pk=candidate.pk)
    )
    proposed = {
        field: getattr(candidate, field)
        for field in (*DELIVERY_FIELDS, *DOCUMENT_FIELDS)
    }
    locked = locked_field_errors(stored, proposed)
    document, billing = document_errors(stored, proposed)
    for field, value in billing.items():
        setattr(candidate, field, value)
    return {
        **{
            field: [ValidationError(m, code=ORDER_FIELD_LOCKED) for m in found]
            for field, found in locked.items()
        },
        **{
            field: [ValidationError(m) for m in found]
            for field, found in document.items()
            if field not in locked
        },
        **_tracking_errors(stored, candidate),
    }


PRICED_ADDRESS_LOCKED = _(
    "This can't change once the order is placed: the shipping cost and VAT "
    "were priced for it."
)
VOUCHER_DELIVERY_LOCKED = _(
    "The order has a courier voucher, so its delivery can't change: the "
    "address, the carrier and the delivery method. Cancel the voucher first "
    "(or contact the courier), then change it."
)
CANCELED_NUMBER = _(
    "This is the number of a voucher that was canceled. Give the number of the "
    "parcel that is sent."
)
HAS_VOUCHER: dict[VoucherState, StrOrPromise] = {
    VoucherState.ISSUED: _(
        "The order has a courier voucher, so it takes no other tracking "
        "number. If the parcel goes another way, cancel the voucher first."
    ),
    VoucherState.REQUESTED: _(
        "The courier was asked for the order's voucher and has not answered "
        "yet, so the order takes no other tracking number. Try again in a few "
        "minutes: the voucher's number is added when it comes."
    ),
    VoucherState.UNKNOWN: _(
        "It is not known whether the courier issued a voucher for this order, "
        "so it takes no other tracking number. Settle it first on the order's "
        "courier shipment."
    ),
}
NUMBER_MISSING = _(
    "The courier has voucher {number} for this order. Write its number, or the "
    "number of the parcel you send in its place."
)
VOUCHER_KEEPS_THE_ORDER: dict[VoucherState, StrOrPromise] = {
    VoucherState.ISSUED: _(
        "The order has a courier voucher, so it can't be deleted. Cancel the "
        "voucher first."
    ),
    VoucherState.REQUESTED: _(
        "The courier was asked for the order's voucher and has not answered "
        "yet, so the order can't be deleted. Try again in a few minutes."
    ),
    VoucherState.UNKNOWN: _(
        "It is not known whether the courier issued a voucher for this order, "
        "so it can't be deleted. Settle it first on the order's courier "
        "shipment."
    ),
}
PARCEL_KEEPS_THE_ORDER = _(
    "The courier has taken the order's parcel, so the order can't be deleted."
)
PICKUP_POINT_ADDRESS_LOCKED = _(
    "A pickup-point order is delivered to its point's address, which can't "
    "be changed."
)
RECEIPT_CARRIES_NO_IDENTITY = _(
    "A receipt carries no buyer tax identity. Clear it, or make the "
    "document an invoice."
)
