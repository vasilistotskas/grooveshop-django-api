"""What the ACS service modules share: the voucher request payload's
helpers, the age of a mint claim, and the order statuses a shipment's state
maps to.

Each concern of the ACS service is a class of classmethods in its own module
of this package, so callers never instantiate one and a test patches a
method on its class (``patch.object(AcsVoucherMinting, ...)``) to reach
every caller. The concurrency model mirrors
``shipping_boxnow.services``: any state-changing method
takes a ``select_for_update`` lock on the shipment row before mutating, so
simultaneous Celery task runs and admin actions never race.
"""

from __future__ import annotations

import logging
import unicodedata
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django.utils import timezone, translation
from django.utils.dateparse import parse_datetime

from core.enum import FloorChoicesEnum
from country.address import normalize_postcode, postcode_matches
from country.models import Country
from order.models.order import Order
from shipping.enum import ParcelOutcome
from shipping.services import CourierNotes
from shipping_acs import config as acs_config
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import AcsAPIError

logger = logging.getLogger(__name__)


# State-transition tables (string literals to avoid importing
# order.enum.status at module import time and risking a circular
# import chain since src/order/checkout/service.py imports shipping providers).

SHIPPED_STATES: frozenset[AcsShipmentState] = frozenset(
    {
        AcsShipmentState.IN_TRANSIT,
        AcsShipmentState.AT_DESTINATION,
        AcsShipmentState.OUT_FOR_DELIVERY,
        # A failed delivery attempt is proof the parcel was shipped.
        # Without it, a parcel whose FIRST observed summary was already
        # "attempted" (fast routes deliver-or-fail between two polls)
        # never bridged PROCESSING → SHIPPED: prod order 267 sat at
        # PROCESSING for ten days while ACS held it at the branch and
        # texted the customer four times (2026-09-20).
        AcsShipmentState.ATTEMPTED,
    }
)


# What each state says of how the parcel ended. RETURNED is one that turned
# around, ten days after it could not be delivered (its REST manual, April 2026,
# p. 20): the store has it once ACS delivered it back (``BACK_IN_STORE``). A
# canceled voucher does not say: it can be retired before the pickup or while
# the parcel travels. No report of ACS gives LOST.
PARCEL_OUTCOME: dict[str, ParcelOutcome] = {
    AcsShipmentState.DELIVERED: ParcelOutcome.DELIVERED,
    AcsShipmentState.RETURNED: ParcelOutcome.COMING_BACK,
    AcsShipmentState.LOST: ParcelOutcome.LOOKED_FOR,
    AcsShipmentState.CANCELED: ParcelOutcome.UNCLEAR,
}


# Subset of ACS_Create_Voucher params we mirror onto ``shipment.metadata
# ['create_request']`` so a future "did X actually leave us?" question
# (notes, COD amount, locker id, weight, …) can be answered from the
# DB without re-running the payload builder. Strictly operational —
# recipient PII (name/address/phone/email) is intentionally excluded
# because shipment.metadata is not cleared by GDPR anonymisation
# (see src/user/services/gdpr.py) and we don't want a shadow PII copy.
_AUDIT_REQUEST_FIELDS: tuple[str, ...] = (
    "Pickup_Date",
    "Sender",
    # ISO-2 country code (e.g. "GR") — drives cross-border routing,
    # NOT PII. Included so a future "wrong country" report can be
    # answered from metadata without re-running the builder.
    "Recipient_Country",
    "Charge_Type",
    "Item_Quantity",
    "Weight",
    "Cod_Ammount",
    "Cod_Payment_Way",
    "Acs_Delivery_Products",
    "Acs_Station_Destination",
    "Acs_Station_Branch_Destination",
    "Reference_Key1",
    "Reference_Key2",
    "Language",
    "Delivery_Notes",
)


def _floor_label(order: Order) -> str:
    """The order's floor as the courier reads it: the choice's Greek label
    ("2ος όροφος"), the text the checkout shows, or "" without one.

    It rides in ``Delivery_Notes`` (free text by ACS's manual, p. 7). The
    manual's ``Recipient_Floor`` gives no format or allowed values (p. 6),
    so the field is not sent until an ACS stage voucher shows how a value
    lands; the floor then moves there and out of the notes.
    """
    if not order.floor:
        return ""
    if order.floor not in FloorChoicesEnum.values:
        # The column's choices are not a database constraint: a value
        # outside them must not keep the voucher from being issued.
        logger.warning(
            "Order %s has a floor outside the choices: %r",
            order.id,
            order.floor,
        )
        return ""
    with translation.override("el"):
        return str(FloorChoicesEnum(order.floor).label)


def recipient_name(order: Order) -> str:
    """``Recipient_Name`` as every voucher request sends it."""
    return f"{order.first_name} {order.last_name}".strip() or order.email


def comparable(text: object) -> str:
    """A name reduced to what survives ACS's spelling of it: no accents,
    no case, single spaces. The manual shows only masked upper-case
    values (``ACS_Trackingsummary``, p. 19), so nothing finer is
    compared."""
    decomposed = unicodedata.normalize("NFD", str(text or ""))
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(bare.casefold().split())


def mint_claim_age(started_raw: object) -> float | None:
    """Age in seconds of a ``mint_started_at`` stamp, None when unreadable."""
    if not started_raw:
        return None
    started = parse_datetime(str(started_raw))
    if started is None:
        return None
    if started.tzinfo is None:
        started = timezone.make_aware(started)
    return (timezone.now() - started).total_seconds()


def voucher_pickup_date(params: dict[str, Any]) -> date:
    """The ``Pickup_Date`` a voucher request carried (the voucher's own
    pickup date at ACS), today when it is unreadable."""
    try:
        return date.fromisoformat(str(params.get("Pickup_Date")))
    except ValueError:
        return timezone.localdate()


def stale_claim_message(age: float) -> str:
    return (
        f"A voucher request started {age:.0f}s ago and its result was never "
        "saved (the worker stopped, or is still waiting on ACS)."
    )


def audit_envelope(params: dict[str, Any], order: Order) -> dict[str, Any]:
    """Return a PII-scrubbed copy of the create-voucher params, built
    with them (``create_voucher_for_order``) from the same order.

    ``Delivery_Notes`` is recorded as the customer's note the voucher
    carried (:attr:`CourierNotes.customer_part`), without the floor and
    the address line 2 that ride ahead of it: those are the recipient's
    address, which this copy does not hold.
    """
    envelope = {k: params[k] for k in _AUDIT_REQUEST_FIELDS if k in params}
    if "Delivery_Notes" in envelope:
        envelope["Delivery_Notes"] = delivery_notes(order).customer_part
    return envelope


def delivery_notes(order: Order) -> CourierNotes:
    """The voucher's ``Delivery_Notes``: the floor, the address line 2
    and the customer's note. The floor and the address line come first:
    ACS's ``Recipient_Address`` is the street alone, so they ride here."""
    return CourierNotes(
        floor=_floor_label(order),
        address_line_2=order.address_line_2,
        customer_notes=order.customer_notes,
    )


def kg_from_grams(weight_grams: int | None) -> str:
    """Convert internal grams → ACS's kilogram-decimal payload value.

    Returns a Greek-locale comma-decimal string (e.g. ``"0,5"``).
    ACS parses numeric strings with the Greek convention — dot is the
    thousands separator and comma is the decimal — so ``"0.5"`` is
    read as ``5`` KG and a single small parcel ends up billed at the
    5 KG tariff. Sending the comma form keeps the kg value intact.

    Values below the chargeable minimum (per PDF: ``min ή 0.5``) are
    clamped up; values above the safety ceiling are clamped down with
    a warning so a single bad row can't dead-letter the
    create-voucher Celery task fan-out. Both bounds come from the
    ACS provider's metadata (``min_weight_kg`` / ``max_weight_kg``)
    so operators can adjust without a redeploy.
    """

    min_kg = acs_config.min_voucher_weight_kg()
    max_kg = acs_config.max_voucher_weight_kg()

    grams = int(weight_grams or 0)
    if grams <= 0:
        kg = min_kg
    else:
        kg = (Decimal(grams) / Decimal(1000)).quantize(Decimal("0.001"))
        kg = max(kg, min_kg)
        if kg > max_kg:
            logger.warning(
                "Clamping ACS voucher weight from %s kg to %s kg — "
                "likely a unit mix-up upstream.",
                kg,
                max_kg,
            )
            kg = max_kg

    # Trim trailing zeros (12.000 → 12.0) then swap dot → comma for
    # Greek locale parsing on the ACS side.
    text = f"{kg.normalize():f}"
    if "." not in text:
        text = f"{text}.0"
    return text.replace(".", ",")


def zipcode_for_acs(order: Order, country_code: str) -> str:
    """Return the order's postcode in the form ACS accepts, or refuse.

    ACS rejects any space in ``Recipient_Zipcode`` (order 57,
    2026-05-15: the Greek convention ``"848 00"`` came back as the
    generic ``"Error fill data error"``), and the ACS REST API guide §3
    shows the field as a bare number (``17778``). So a valid postcode
    goes out with its space removed.

    An invalid one is refused HERE, naming the field. Blanking it (the
    old digits-only filter turned four letters into ``""``) sent a
    voucher ACS could only answer with the same generic error, which
    says nothing about which field is wrong — prod order 316,
    2026-09-24. The rule is the one checkout and the admin apply
    (``country.address.postcode_matches``), read against the
    same ``Country`` row the voucher's ``Recipient_Country`` names.
    """

    country = order.country or Country.objects.filter(pk=country_code).first()
    zipcode = order.zipcode or ""
    if country is None or not postcode_matches(country, zipcode):
        raise AcsAPIError(
            alias="ACS_Create_Voucher",
            error_message=(
                f"Recipient_Zipcode: order {order.id} has no valid postcode "
                f"for country {country_code} ({len(zipcode)} character(s) "
                "on the order). Correct the postcode on the order."
            ),
        )
    return normalize_postcode(zipcode).replace(" ", "")


def normalize_phone_for_acs(value: object) -> str:
    """Return the 10-digit local Greek phone format ACS expects.

    The ACS payload sample treats ``Recipient_Phone`` /
    ``Recipient_Cell_Phone`` as bare integers (``2115005000``,
    ``699999999``) with no country prefix. ``order.phone`` is a
    ``phonenumber_field.PhoneNumber`` whose ``str()`` is E.164
    (``+306989424342``), which ACS rejects.

    ``PhoneNumber.national_number`` is the cleanest extractor. As a
    fallback for plain-string inputs we strip non-digit characters and
    drop a leading ``30`` / ``0030`` country code — but only when the
    remaining length is exactly 10, so an ambiguous mistyped value is
    left unchanged for ACS to flag rather than silently truncated.
    """
    if value is None or value == "":
        return ""
    national = getattr(value, "national_number", None)
    if national:
        return str(national)
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    for prefix in ("0030", "30"):
        if digits.startswith(prefix) and len(digits) - len(prefix) == 10:
            return digits[len(prefix) :]
    return digits


def parse_dt(value: Any) -> datetime | None:
    """Parse an ACS ISO datetime string and ensure tz-awareness.

    ACS datetimes come back as naive ISO strings (``"2020-09-05T00:00:00"``).
    We make them aware in the project's default timezone so ORM
    comparisons + admin renders behave consistently.
    """
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = timezone.make_aware(parsed)
    return parsed
