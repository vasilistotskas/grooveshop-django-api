"""What the BoxNow service modules share: credentials and request shapes."""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from django.utils.translation import gettext_lazy as _

from order.models.order import Order
from shipping_boxnow.enum import (
    BoxNowPaymentMode,
)
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
)
from tenant import credentials as tenant_credentials

logger = logging.getLogger(__name__)


#: The status of a canceled order: its shipment gets no parcel.
CANCELED_ORDER_STATUS = "CANCELED"


#: What staff do with a parcel BoxNow kept for a deleted order.
CANCEL_AT_BOXNOW = _(
    "Find the order's parcel with BOX NOW and cancel it there. Until then BOX "
    "NOW can charge it."
)


class NothingShips(StrEnum):
    """Why no parcel is to leave for an order (``Order.ships_nothing``), as the
    records of its BoxNow shipment say it."""

    CANCELED = "canceled"
    DELETED = "deleted"
    REFUNDED = "refunded in full"

    @classmethod
    def of(cls, order: Order) -> NothingShips:
        """Of an order that ships nothing."""
        if order.status == CANCELED_ORDER_STATUS:
            return cls.CANCELED
        return cls.DELETED if order.is_deleted else cls.REFUNDED

    @property
    def sentence(self) -> str:
        what = "order's payment" if self is self.REFUNDED else "order"
        return f"The {what} was {self}"


def boxnow_order_number(order_id: int) -> str:
    """The ``orderNumber`` BoxNow knows this order by.

    One definition for the creation payload and the lookup by
    ``orderNumber`` (``GET /api/v1/parcels?orderNumber=``, API Manual v7.2,
    §6.5.3), so the two can never ask about different numbers.
    """
    return str(order_id)


def creation_attempted(metadata: dict) -> bool:
    """Whether a creation of this shipment's parcel may have reached BoxNow.

    Phase 1 of ``create_shipment_for_order`` stamps
    ``metadata['mint_started_at']`` before the request is sent, and the key
    stays (set to None) whatever the request did next; a refused or failed
    request also leaves ``metadata['last_error']``. A shipment with neither
    was never sent: the order was not paid, the store had no credentials,
    or the creation task never ran.
    """
    return "mint_started_at" in metadata or bool(metadata.get("last_error"))


def last_error_record(exc: BoxNowAPIError) -> dict[str, Any]:
    """The ``metadata['last_error']`` record of a failed creation."""
    return {
        "type": "BoxNowAPIError",
        "code": exc.code,
        "message": exc.message,
        "status_code": exc.status_code,
        "response_text": exc.response_text[:500],
    }


# Subset of the deliveryRequest payload we mirror onto ``shipment.metadata
# ['create_request']`` so a future "did X actually leave us?" question
# (description/notes, COD amount, locker id, weight, …) can be answered
# from the DB without re-running the payload builder. Strictly
# operational — destination/origin contact details are intentionally
# excluded because shipment.metadata is not cleared by GDPR
# anonymisation (see src/user/services/gdpr.py).
_AUDIT_REQUEST_FIELDS: tuple[str, ...] = (
    "orderNumber",
    "description",
    "invoiceValue",
    "paymentMode",
    "amountToBeCollected",
)


def audit_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a PII-scrubbed copy of the BoxNow deliveryRequest payload.

    Includes the operational subset plus ``destination.locationId``
    (locker id — not PII) and the ``items`` array (weights /
    compartment size / value — not PII). Keys mirror the BoxNow
    payload shape (camelCase) so a reader who knows the API can
    grep this envelope by the same field names.
    """
    envelope: dict[str, Any] = {
        k: payload[k] for k in _AUDIT_REQUEST_FIELDS if k in payload
    }
    dest = payload.get("destination") or {}
    if "locationId" in dest:
        envelope["destination"] = {"locationId": dest["locationId"]}
    if payload.get("items"):
        envelope["items"] = payload["items"]
    return envelope


def delivery_terms(delivery_request: Any) -> dict[str, Any]:
    """Where a delivery request sends its parcel and what it collects.

    The locker (``destination.locationId``), ``paymentMode`` and, for a
    ``cod`` parcel, ``amountToBeCollected``, read from a creation payload
    or from a listed parcel's ``deliveryRequest`` (API Manual v7.2,
    §6.5.3; partner-api-1.68.yaml, ``DeliveryRequest``), so a parcel
    BoxNow holds can be compared with the request this shipment would
    send. A value that is missing or cannot be read is None, which no
    payload sends for the locker or the mode.
    """
    request = delivery_request if isinstance(delivery_request, dict) else {}
    destination = request.get("destination")
    locker = (
        destination.get("locationId") if isinstance(destination, dict) else None
    )
    mode = request.get("paymentMode")
    amount: Decimal | None = None
    if mode == BoxNowPaymentMode.COD:
        try:
            parsed = Decimal(str(request.get("amountToBeCollected")))
        except InvalidOperation:
            parsed = None
        amount = parsed if parsed is not None and parsed.is_finite() else None
    return {
        "destination.locationId": None if locker is None else str(locker),
        "paymentMode": mode,
        "amountToBeCollected": amount,
    }


# BoxNow's voucher template prints ``items[].weight`` directly with a
# ``kg`` label and 2-decimal formatting — empirically verified by
# inspecting a stage voucher: sending ``189`` printed ``189.00 kg`` (NOT
# 0.189 kg). So the field is **kilograms**, not grams. The P421 cap
# (0..10^6) therefore caps kilograms — generous, but BoxNow's max
# physical compartment is ~30 kg so any sane parcel passes through
# the bound easily.
_BOXNOW_MAX_WEIGHT_KG = 1_000_000.0


def format_parcel_weight_kg(weight_grams: int | None) -> float:
    """Convert internal grams → BoxNow's kilogram-decimal payload value.

    Internally we store weight as integer grams (``weight_grams``) for
    precision. BoxNow's delivery-request API expects ``items[].weight``
    in **kilograms** (their voucher template stamps the value verbatim
    as ``N.NN kg``), so we divide by 1000 and round to 3 decimals
    (gram-level precision while staying inside BoxNow's expected
    decimal scale).

    A None / zero / negative input becomes ``0.0`` per BoxNow PDF
    §3.4 ("if parcel weight unknown pass 0"). Values above the P421
    cap are clamped + logged so a single corrupt row can't dead-letter
    the whole BoxNow Celery task fan-out.
    """
    if weight_grams is None or weight_grams <= 0:
        return 0.0
    weight_kg = round(weight_grams / 1000.0, 3)
    if weight_kg > _BOXNOW_MAX_WEIGHT_KG:
        logger.warning(
            "Clamping BoxNow parcel weight %s kg to BoxNow's max %s kg "
            "(P421 prevention). Likely a unit mix-up upstream — check "
            "the product's MeasurementField unit.",
            weight_kg,
            _BOXNOW_MAX_WEIGHT_KG,
        )
        return _BOXNOW_MAX_WEIGHT_KG
    return weight_kg


#: The ``Tenant.box_now_*`` fields BoxNow needs, in the order they are
#: reported. Each one's help text says "empty disables BoxNow" and none has a
#: stand-in. ``box_now_notify_phone`` is not here: BoxNow's integration
#: manual (§4.4, "Request a delivery") asks for the sender's name only; the
#: phone goes out as ``origin.contactNumber`` when the store set one.
REQUIRED_TENANT_FIELDS = (
    ("box_now_client_id", "client_id"),
    ("box_now_client_secret", "client_secret"),
    ("box_now_partner_id", "partner_id"),
    ("box_now_warehouse_id", "warehouse_id"),
)


def missing_credentials() -> list[str]:
    """The required ``Tenant.box_now_*`` fields the active tenant left empty."""
    creds = tenant_credentials.box_now_credentials()
    return [field for field, key in REQUIRED_TENANT_FIELDS if not creds[key]]


def is_configured() -> bool:
    """Return True when the active tenant has set every BoxNow field.

    The single source of truth for "BoxNow is on for this store": empty
    means off, as the store profile says. Used by
    ``BoxNowCarrier.is_kind_enabled`` (hides BoxNow from checkout
    entirely when False), by ``create_shipment_for_order`` (raises
    ``BoxNowConfigError`` rather than send a parcel with made-up origin
    data) and by the BoxNow fanout Celery tasks (skip an unconfigured
    tenant cleanly instead of raising ``BoxNowConfigError``).
    """
    return not missing_credentials()
