"""What may change on an order that is already placed.

The one place for the rules, called by every path that writes a placed
order's data: the API's ``OrderWriteSerializer`` and the admin's change form
(through ``Order.clean()``). A new write path calls these functions; it does
not copy a rule. Each takes the order as stored and the values a write
proposes, and answers the fields it refuses with a message each, none when
the write is allowed.

- :func:`locked_field_errors`: the delivery address and the carrier. The
  country and region are never changed (the shipping cost and the VAT were
  priced for them); the rest of the address, the carrier and the delivery
  method are locked for everyone from the moment the order has a courier
  voucher that nobody canceled, or a request for one in flight.
- :func:`pickup_point_address_errors`: the delivery address of a pickup-point
  order is its point's; the API refuses a write over it.
- :func:`document_errors`: the invoice or the receipt (the buyer's tax
  identity) stays what checkout accepts.

Judged only against what a write changes, so an old order whose data
predates a rule can still be saved for an unrelated reason.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
lazy from django_stubs_ext import StrOrPromise

from order.checkout.billing import missing_invoice_identity
from order.enum.document_type import OrderDocumentTypeEnum
from order.models.order import Order
from shipping.enum import ShippingKind
from shipping.services import ShippingService

#: The error code of a refusal to change a field of a placed order.
ORDER_FIELD_LOCKED = "order_field_locked"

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


def document_errors(order: Order, proposed: Mapping[str, Any]) -> Errors:
    """What *proposed* makes of the order's document that checkout would
    refuse: an invoice names the buyer's tax identity (the ΑΦΜ, the
    company, the tax office, the activity), and a receipt carries none of
    it (``order.checkout.billing``).

    Judged when *proposed* changes the document type or a billing field.
    """
    if not _changed(order, proposed, DOCUMENT_FIELDS):
        return {}
    values = {
        field: proposed.get(field, getattr(order, field))
        for field in DOCUMENT_FIELDS
    }
    if values["document_type"] == OrderDocumentTypeEnum.INVOICE:
        return {
            field: [message]
            for field, message in missing_invoice_identity(values).items()
        }
    return {
        field: [RECEIPT_CARRIES_NO_IDENTITY]
        for field in Order.BILLING_FIELDS
        if values[field]
    }


def model_errors(candidate: Order) -> dict[str, list[ValidationError]]:
    """The rules above for a form's *candidate* order (``Order.clean()``):
    its fields as the form set them, against the row as stored. An order
    not saved yet is not judged."""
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
    return {
        **{
            field: [ValidationError(m, code=ORDER_FIELD_LOCKED) for m in found]
            for field, found in locked.items()
        },
        **{
            field: [ValidationError(m) for m in found]
            for field, found in document_errors(stored, proposed).items()
            if field not in locked
        },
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
PICKUP_POINT_ADDRESS_LOCKED = _(
    "A pickup-point order is delivered to its point's address, which can't "
    "be changed."
)
RECEIPT_CARRIES_NO_IDENTITY = _(
    "A receipt carries no buyer tax identity. Clear it, or make the "
    "document an invoice."
)
