"""Application-level orchestration for ACS deliveries.

All public methods are classmethods so callers never instantiate the
service.  Concurrency model mirrors :class:`shipping_boxnow.services.\
BoxNowService`: any state-changing method takes a ``select_for_update``
lock on the shipment row before mutating, so simultaneous Celery task
runs and admin actions never race.
"""

from __future__ import annotations

import hashlib
import json
import logging
import unicodedata
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import TYPE_CHECKING, Any, NoReturn

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone, translation
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext

from core.cache.invalidation import mark_model_stale
from core.enum import FloorChoicesEnum
from emails.send import send_email
from pay_way.enum.settlement import PaySettlement
from shipping.enum import ShippingKind
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
)
from shipping.locks import lock_with_order
from shipping.services import DELIVERY_NOTES_MAX_LEN, CourierNotes
from shipping_acs import poll_schedule, voucher_hold
from shipping_acs.client import TRACKING_SUMMARY_ALIAS, AcsClient
from shipping_acs.emails import UnrecognisedVouchers, VoucherRequestUnknown
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsBusyError,
    AcsError,
    AcsOutcomeUnknownError,
    AcsRetryableError,
    AcsUndocumentedHttpError,
    AcsUnprintedVouchersError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestNotSentError,
    AcsVoucherRequestUnknownError,
    AcsVoucherResolutionError,
)
from shipping_acs.models import (
    AcsPickupList,
    AcsPickupListRun,
    AcsShipment,
    AcsStation,
    AcsTrackingEvent,
    AcsUnrecognisedVoucher,
)
from shipping_acs.models.pickup_list_run import AcsPickupListRunOutcome
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from tenant.celery import dispatch_on_commit
from tenant.credentials import tenant_site_name
from tenant.staff_actors import staff_id

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from order.models.order import Order
    from shipping_acs.models import AcsCodPayout

logger = logging.getLogger(__name__)

#: ``Order.payment_method`` of an order ACS collected cash for, and the
#: provider of its payment-ledger row.
_COD_PAYMENT_METHOD = "acs_cod"


# State-transition tables (string literals to avoid importing
# order.enum.status at module import time and risking a circular
# import chain since src/order/checkout/service.py imports shipping providers).

_SHIPPED_STATES: frozenset[AcsShipmentState] = frozenset(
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

# ``ACS_TrackingDetails`` checkpoint actions that ACS records BEFORE the
# parcel physically leaves the sender: label prints and the pickup-list
# print. Every other checkpoint (pickup scan, departure, hub, arrival at
# the branch, Smartpoint drop, SMS to the recipient, …) means the parcel
# is on its way. Read together with the summary because the summary
# alone is not enough: ``shipment_status=5`` with ``delivery_flag=0`` and
# no non-delivery reason is what ACS reports for a parcel waiting at a
# Smartpoint (prod order 284) and for one in the delivery branch's hands
# (prod order 287 until it was delivered), and the mapping leaves that
# at ``current`` — which for a parcel picked up between two polls is
# still ``new``. Prod order 83, never handed over in 121 days, carries
# exactly these two print checkpoints and nothing else.
_PRE_DISPATCH_CHECKPOINT_PREFIXES: tuple[str, ...] = ("ΕΚΤΥΠΩΣΗ",)
_PRE_SHIPPED_ORDER_STATUSES: frozenset[str] = frozenset(
    {"PENDING", "PROCESSING"}
)
TERMINAL_ORDER_STATUSES: frozenset[str] = frozenset(
    {"DELIVERED", "COMPLETED", "CANCELED", "RETURNED", "REFUNDED"}
)

_LABEL_CACHE_TTL = 3600  # 1 hour, mirrors BoxNow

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


def _recipient_name(order: Order) -> str:
    """``Recipient_Name`` as every voucher request sends it."""
    return f"{order.first_name} {order.last_name}".strip() or order.email


def _comparable(text: object) -> str:
    """A name reduced to what survives ACS's spelling of it: no accents,
    no case, single spaces. The manual shows only masked upper-case
    values (``ACS_Trackingsummary``, p. 19), so nothing finer is
    compared."""
    decomposed = unicodedata.normalize("NFD", str(text or ""))
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(bare.casefold().split())


def _claim_age(started_raw: object) -> float | None:
    """Age in seconds of a ``mint_started_at`` stamp, None when unreadable."""
    if not started_raw:
        return None
    started = parse_datetime(str(started_raw))
    if started is None:
        return None
    if started.tzinfo is None:
        started = timezone.make_aware(started)
    return (timezone.now() - started).total_seconds()


def _voucher_pickup_date(params: dict[str, Any]) -> date:
    """The ``Pickup_Date`` a voucher request carried (the voucher's own
    pickup date at ACS), today when it is unreadable."""
    try:
        return date.fromisoformat(str(params.get("Pickup_Date")))
    except ValueError:
        return timezone.localdate()


def _stale_claim_message(age: float) -> str:
    return (
        f"A voucher request started {age:.0f}s ago and its result was never "
        "saved (the worker stopped, or is still waiting on ACS)."
    )


def _audit_envelope(params: dict[str, Any], order: Order) -> dict[str, Any]:
    """Return a PII-scrubbed copy of the create-voucher params, built
    with them (``create_voucher_for_order``) from the same order.

    ``Delivery_Notes`` is recorded as the customer's note the voucher
    carried (:attr:`CourierNotes.customer_part`), without the floor and
    the address line 2 that ride ahead of it: those are the recipient's
    address, which this copy does not hold.
    """
    envelope = {k: params[k] for k in _AUDIT_REQUEST_FIELDS if k in params}
    if "Delivery_Notes" in envelope:
        envelope["Delivery_Notes"] = _delivery_notes(order).customer_part
    return envelope


def _delivery_notes(order: Order) -> CourierNotes:
    """The voucher's ``Delivery_Notes``: the floor, the address line 2
    and the customer's note. The floor and the address line come first:
    ACS's ``Recipient_Address`` is the street alone, so they ride here."""
    return CourierNotes(
        floor=_floor_label(order),
        address_line_2=order.address_line_2,
        customer_notes=order.customer_notes,
    )


def _kg_from_grams(weight_grams: int | None) -> str:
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
    from shipping_acs import config as acs_config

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


def _zipcode_for_acs(order: Order, country_code: str) -> str:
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
    (``core.validators.address.postcode_matches``), read against the
    same ``Country`` row the voucher's ``Recipient_Country`` names.
    """
    from core.validators.address import normalize_postcode, postcode_matches
    from country.models import Country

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


def _normalize_phone_for_acs(value: object) -> str:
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


def _has_left_sender(details: list[dict[str, Any]]) -> bool:
    """True when the tracking history holds a checkpoint past the print.

    See ``_PRE_DISPATCH_CHECKPOINT_PREFIXES``. Only consulted when the
    summary still says ``new``; once ACS reports a clearer state the
    summary wins, and terminal states never come through here.
    """
    for row in details:
        action = (row.get("checkpoint_action") or "").strip().upper()
        if not action:
            continue
        if action.startswith(_PRE_DISPATCH_CHECKPOINT_PREFIXES):
            continue
        return True
    return False


def _event_fingerprint(
    *,
    shipment_id: int,
    event_time: str,
    action: str,
    location: str,
    notes: str = "",
) -> str:
    """Stable idempotency key for ``AcsTrackingEvent``.

    SHA-1 of the five fields that uniquely identify an
    ACS_TrackingDetails row.  Replaces BoxNow's ``webhook_message_id``
    since ACS doesn't issue per-event IDs.

    ``notes`` is included so two distinct events at the same
    ``event_time``/``action``/``location`` (e.g. delivery-attempt
    failures with different reason codes) land as separate rows
    instead of merging into one and losing the first event's notes.
    """
    blob = f"{shipment_id}|{event_time}|{action}|{location}|{notes}"
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


class _PickupRunTrace:
    """What one pickup-list attempt saw, written out as an
    :class:`AcsPickupListRun` whatever the attempt came to."""

    def __init__(self, pickup_date: date, *, issued_by_id: int | None):
        self.pickup_date = pickup_date
        self.issued_by_id = issued_by_id
        self.started_at = timezone.now()
        self.candidate_vouchers: list[str] = []
        self.unprinted_acs: list[str] = []
        self.unprinted_local: list[str] = []
        self.acs_message = ""
        self.adopted = False
        self.silent = False

    def finish(
        self,
        outcome: str,
        *,
        error_message: str = "",
        pickup_list: AcsPickupList | None = None,
    ) -> None:
        """Persist the run. A failed write is logged, never raised: the
        attempt it describes has already happened at ACS."""
        try:
            with transaction.atomic():
                AcsPickupListRun.objects.create(
                    pickup_date=self.pickup_date,
                    started_at=self.started_at,
                    outcome=outcome,
                    candidate_vouchers=self.candidate_vouchers,
                    unprinted_vouchers_acs=self.unprinted_acs,
                    unprinted_vouchers_local=self.unprinted_local,
                    acs_message=self.acs_message,
                    error_message=error_message,
                    pickup_list=pickup_list,
                    issued_by_id=self.issued_by_id,
                )
        except Exception:
            logger.warning(
                "Could not record the ACS pickup list run for %s",
                self.pickup_date,
                exc_info=True,
            )


class AcsService:
    """Application-level orchestration for ACS deliveries."""

    # ------------------------------------------------------------------
    # Voucher creation
    # ------------------------------------------------------------------

    # How long another Celery worker waits before re-attempting after
    # picking up a shipment that another instance has already started
    # minting. Larger than the ACS HTTP timeout (15s) plus urllib3
    # retry budget so a healthy mint always wins; smaller than Celery's
    # task timeout so a crashed worker doesn't permanently strand a
    # shipment.
    #
    # Bumped 90 → 300 after stage order 682 (2026-04-29) leaked an
    # orphan voucher: the ACS round-trip exceeded 90s under load, a
    # second worker observed the expired claim and re-minted. 5 min
    # still recovers a crashed worker within one Celery task-timeout
    # window while giving healthy slow mints enough budget.
    _MINT_CLAIM_TTL_SECONDS = 300

    @classmethod
    def create_voucher_for_order(cls, order: Order) -> AcsShipment:
        """Issue a voucher for ``order`` via ``ACS_Create_Voucher``.

        Three-phase design that survives a connection-level failure
        between the API success and the local save:

        1. **Claim** — short atomic block: lock the shipment row,
           short-circuit on existing ``voucher_no``, sync ``cod_amount``,
           and stamp ``metadata['mint_started_at']``. The claim
           prevents two concurrent Celery workers from both POSTing
           ``ACS_Create_Voucher`` and minting duplicate vouchers.
        2. **API call** — no DB lock, no open transaction. Network
           latency or `idle_in_transaction_session_timeout` can no
           longer roll back the local save.
        3. **Persist** — fresh atomic + ``select_for_update`` race
           check. If another worker has already saved a voucher, our
           voucher becomes the duplicate: its number is recorded in
           ``metadata['orphan_vouchers']`` and the transaction commits.
        4. **Delete an unused answer** — no DB lock, no open transaction
           (#640): ``ACS_Delete_Voucher`` for that duplicate, then the
           number comes off the orphan list, or stays there when the
           delete fails (:meth:`_delete_unused_voucher`). Returns the
           row the other worker saved.

        **A voucher request of unknown outcome is never sent again**
        (#622). ``ACS_Create_Voucher`` has no idempotency key and no
        documented call finds a voucher by our reference before it is on
        a pickup list (manual, April 2026, p. 7-9, 21-22), so a request
        that may have reached ACS without an answer
        (:class:`AcsOutcomeUnknownError`, an exception the client does
        not classify, a success envelope with neither a ``Voucher_No``
        nor an ``Error_Message``, or a claim older than its TTL left by
        a stopped worker) sets ``voucher_request_unknown_at``, alerts the
        store once and raises :class:`AcsVoucherRequestUnknownError`, now
        and on every later call, until staff resolve it with
        :meth:`adopt_voucher` or :meth:`request_voucher_again`. Only a
        request that never reached ACS, or that ACS refused, releases the
        claim for a retry.

        **While ACS is failing the request waits** (#631). The unknown
        outcome of a request sent here begins the store's voucher hold
        (``shipping_acs.voucher_hold``). While it is in force nothing is
        sent: the shipment is stamped ``voucher_request_held_at`` and
        :class:`AcsVoucherRequestHeldError` is raised, before the claim
        or, for a request that waited for a slot while the hold began,
        from the slot itself with the claim released.
        ``issue_held_acs_vouchers`` sends it once ACS answers again. The
        stamp goes only when ACS answers the request (a voucher, a
        refusal), its outcome becomes unknown, or the order can no longer
        be sent (it awaits payment again, its request cannot be built). A
        request that never reached ACS, or that something other than ACS
        answered (an HTTP 4xx outside ACS's envelope) while a hold is in
        force, keeps it, so the sweep still owns it when the task's
        retries are spent. With no hold in force that 4xx is staff's, as
        for any order. What each
        outcome does to the hold is the table in
        ``shipping_acs.voucher_hold``.
        """
        # ----- Phase 1: claim the row + sync COD amount -----
        with transaction.atomic():
            try:
                shipment: AcsShipment = lock_with_order(
                    AcsShipment.objects.filter(order=order)
                )
            except AcsShipment.DoesNotExist as exc:
                raise ValueError(
                    f"Order {order.id} has no AcsShipment row. Create one "
                    "at order-creation time."
                ) from exc

            if shipment.voucher_no:
                logger.info(
                    "create_voucher_for_order: order=%s already has "
                    "voucher_no=%s — returning existing shipment",
                    order.id,
                    shipment.voucher_no,
                )
                return shipment

            # Never mint for an order that ships nothing: canceled, refunded,
            # or its payment all went back (a full refund leaves the order
            # PROCESSING), or a shipment ACS retired. The voucher would
            # hand over goods nobody pays for, and only this lock sees a
            # cancel that landed during a retry's backoff. Like an unpaid
            # order below, it no longer waits for ACS either.
            from shipping_acs.attention import needs_no_voucher

            ships_nothing = needs_no_voucher(shipment)

            # Never mint for an order the shopper still owes online: the
            # voucher would carry Cod_Ammount 0 and hand the parcel over
            # for free. ``shipment.order`` was loaded under this lock, so
            # a payment that landed a moment ago is seen.
            #
            # Such an order no longer waits for ACS either. It waits for
            # the shopper, and the payment that settles it dispatches the
            # mint again (``PaymentSettlementService.handle_payment_succeeded``), held
            # like any other while a hold is in force. Left stamped, the
            # sweep would send it tick after tick to be refused here.
            awaits_payment = shipment.order.awaits_online_payment
            if ships_nothing or awaits_payment:
                stale_claim, hold = "", None
                cls._voucher_request_no_longer_held(
                    shipment,
                    "Held voucher request: order ships nothing"
                    if ships_nothing
                    else "Held voucher request: order awaits payment",
                )
            else:
                # Only an order that is sent needs the store's ACS
                # credentials (``AcsConfigError``): one that ships nothing
                # or awaits payment is refused above whatever they are.
                # Nothing is written before this, so a failure leaves no
                # claim.
                client = AcsClient()
                # A voucher request whose answer was lost: ACS may hold a
                # voucher for this order, and ``ACS_Create_Voucher`` has no
                # idempotency key, so nothing sends another one until staff
                # resolve it (``adopt_voucher`` / ``request_voucher_again``).
                from shipping_acs.attention import voucher_request_unknown

                if voucher_request_unknown(shipment):
                    raise AcsVoucherRequestUnknownError(
                        f"The voucher request for order {order.id} has an "
                        "unknown outcome since "
                        f"{shipment.voucher_request_unknown_at.isoformat()}: "
                        "check ACS before requesting again."
                    )

                metadata = shipment.metadata or {}
                claim_age = cls._expired_claim_age(order, metadata)
                if claim_age is not None:
                    # TTL expired and no voucher_no was persisted. Every
                    # failure before the request releases the claim, so the
                    # worker stopped after the request may have left (stage
                    # order 682, 2026-04-29, leaked a voucher this way). Same
                    # state as a lost answer, never a second request.
                    logger.warning(
                        "create_voucher_for_order: stale mint_started_at "
                        "for order=%s (age=%.1fs > TTL=%ds) without a "
                        "voucher_no — outcome unknown, not re-minting.",
                        order.id,
                        claim_age,
                        cls._MINT_CLAIM_TTL_SECONDS,
                        extra={
                            "order_id": order.id,
                            "shipment_pk": shipment.pk,
                            "carrier": "acs",
                            "phase": "phase1_stale_claim",
                            "claim_age_seconds": claim_age,
                        },
                    )
                    stale_claim = _stale_claim_message(claim_age)
                    hold = None
                    cls._set_voucher_request_unknown(shipment)
                else:
                    stale_claim = ""
                    # ACS is failing: this request waits, with no claim to
                    # expire into the unknown state.
                    hold = voucher_hold.holding()
                    if hold is None:
                        cls._claim_mint(order, shipment, metadata)
                    else:
                        cls._mark_voucher_request_held(shipment)

        if ships_nothing:
            raise ShipmentNotNeededError(order.id)
        if awaits_payment:
            raise ShipmentAwaitingPaymentError(order.id)
        if stale_claim:
            cls._alert_voucher_request_unknown(order.id, stale_claim)
            raise AcsVoucherRequestUnknownError(stale_claim)
        if hold is not None:
            raise voucher_hold.held_error(hold)

        logger.info(
            "create_voucher_for_order: claim acquired for order=%s "
            "shipment=%s — invoking ACS_Create_Voucher",
            order.id,
            shipment.pk,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "acs",
                "phase": "phase1_claim",
            },
        )

        # The claim this request was sent under (stamped in Phase 1): what
        # it may release, turn into an unknown state, or save under.
        our_claim = (shipment.metadata or {}).get("mint_started_at")
        request_id = cls._request_id(shipment, our_claim)

        # ----- Phase 2: API call (no DB lock held) -----
        try:
            params = cls._build_create_voucher_params(order, shipment, client)
            audit_request = _audit_envelope(params, order)
        except Exception as exc:
            # Nothing was sent. Refused locally (an invalid postcode) or
            # failed building the request: record it where the admin
            # reads ACS's own rejections, and release the claim so
            # "Issue ACS voucher now" works the moment the order is fixed.
            # It no longer waits for ACS either: sent again unchanged it
            # would fail the same way on every sweep.
            cls._record_last_error(shipment, {}, exc)
            cls._release_mint_claim(shipment, our_claim, held=False)
            raise
        try:
            result = client.create_voucher(params, request_id=request_id)
        except AcsVoucherRequestNotSentError as exc:
            # Stopped at its slot: the hold began while this request
            # waited for it (stamp it as held), or the hold could not be
            # read (Celery retries). The client sent nothing either way,
            # so there is no ACS error to record.
            cls._release_mint_claim(
                shipment,
                our_claim,
                held=True
                if isinstance(exc, AcsVoucherRequestHeldError)
                else None,
            )
            raise
        except Exception as exc:
            cls._record_last_error(shipment, params, exc)
            if not cls._outcome_is_known(exc):
                cls._voucher_request_lost(order, shipment, exc, our_claim)
            # A known outcome, one of three (the table in
            # ``shipping_acs.voucher_hold``). The claim is released so the
            # retry, the sweep or staff can send the request again.
            if isinstance(exc, AcsRetryableError):
                # Never reached ACS (a connection never made, 403/406,
                # the request cap): an order that was waiting still is,
                # and the turn, if this request had it, is free at once.
                voucher_hold.record_not_sent(request_id)
                held = None
            elif isinstance(exc, AcsUndocumentedHttpError):
                # Not ACS's answer, so nothing was said about the order.
                # While a hold is in force an order that was waiting
                # still is. With none in force its request was an
                # ordinary one: it leaves the sweep, and the task tells
                # staff, instead of being sent again on every tick.
                in_force = voucher_hold.record_no_answer(str(exc), request_id)
                held = None if in_force else False
            else:
                # ACS refused it in its own envelope: staff's to fix.
                voucher_hold.record_refusal(request_id)
                held = False
            cls._release_mint_claim(shipment, our_claim, held=held)
            logger.warning(
                "create_voucher_for_order: API call failed for order=%s "
                "shipment=%s — released mint claim. Error: %s",
                order.id,
                shipment.pk,
                exc,
                extra={
                    "order_id": order.id,
                    "shipment_pk": shipment.pk,
                    "carrier": "acs",
                    "phase": "phase2_api",
                },
            )
            raise

        voucher_no = (result.get("Voucher_No") or "").strip()
        if not voucher_no:
            refusal = (result.get("Error_Message") or "").strip()
            api_error = AcsAPIError(
                alias="ACS_Create_Voucher",
                error_message=refusal
                or "ACS_Create_Voucher answered with neither a Voucher_No "
                "nor an Error_Message.",
                raw=result,
            )
            cls._record_last_error(shipment, params, api_error)
            if not refusal:
                # A success envelope without a number or a reason: ACS
                # executed the call and nothing says it made no voucher.
                cls._voucher_request_lost(order, shipment, api_error, our_claim)
            voucher_hold.record_refusal(request_id)
            cls._release_mint_claim(shipment, our_claim, held=False)
            raise api_error
        voucher_hold.record_voucher(request_id)

        children: list[str] = []
        if shipment.item_quantity > 1:
            try:
                children = client.get_multipart_vouchers(voucher_no)
            except AcsAPIError as exc:
                logger.warning(
                    "ACS_Get_Multipart_Vouchers failed for voucher %s: %s",
                    voucher_no,
                    exc,
                )

        # ----- Phase 3: persist (fresh atomic, race-checked) -----
        unused_answer = False
        with transaction.atomic():
            shipment = lock_with_order(
                AcsShipment.objects.filter(pk=shipment.pk)
            )
            # Our claim was taken (expired, recorded as unknown) and staff
            # have since resolved the check: requested again, so another
            # mint brings the voucher the order uses, or closed it for an
            # order that needs none. They may also have deleted this very
            # voucher in the ACS portal. The answer is stale either way,
            # so it is discarded like a duplicate; while the check is
            # still open, it IS the outcome and is saved below.
            #
            # Which request an unknown state belongs to is recorded with
            # it (``metadata["unknown_request"]``). An answer whose claim
            # is gone is therefore one of three:
            # 1. the unknown state is its own request's: it IS the outcome,
            #    saved below, and ends that state;
            # 2. no unknown state: staff resolved the check (request
            #    again, close): stale;
            # 3. the unknown state belongs to a LATER request (staff
            #    requested again and that request was lost too), or to
            #    none recorded (set before requests carried an identity):
            #    stale too. Saving it would clear a state that is not its
            #    own, and that later request's possible voucher would never
            #    be checked; staff may also have deleted this voucher in
            #    the portal before requesting again. It is not offered for
            #    adoption either: the check staff must resolve is the
            #    later request's, whose voucher they adopt if ACS made one
            #    (or request again), and keeping this one alive for that
            #    would leave two candidate vouchers, one possibly dead. So
            #    it is deleted at ACS, or recorded as our own unused
            #    voucher when ACS refuses, and the later state stays.
            metadata_now = shipment.metadata or {}
            holds_our_claim = metadata_now.get("mint_started_at") == our_claim
            our_unknown_state = (
                shipment.voucher_request_unknown_at is not None
                and metadata_now.get("unknown_request") == our_claim
            )
            stale_answer = not holds_our_claim and not our_unknown_state
            if (shipment.voucher_no and shipment.voucher_no != voucher_no) or (
                not shipment.voucher_no and stale_answer
            ):
                # Another worker won the race, or staff resolved the
                # check while this answer was out. Our voucher is unused.
                extra = {
                    "order_id": order.id,
                    "shipment_pk": shipment.pk,
                    "carrier": "acs",
                    "voucher_no": voucher_no,
                }
                if shipment.voucher_no:
                    logger.warning(
                        "Concurrent voucher mint for order=%s: DB saved %s, "
                        "we minted %s — attempting cancel.",
                        order.id,
                        shipment.voucher_no,
                        voucher_no,
                        extra={**extra, "phase": "phase3_duplicate"},
                    )
                else:
                    logger.warning(
                        "Late answer for order=%s after staff resolved the "
                        "voucher check, or after a later request took its "
                        "place: voucher %s is not saved — deleting it at "
                        "ACS, or keeping it as an orphan if ACS refuses.",
                        order.id,
                        voucher_no,
                        extra={**extra, "phase": "phase3_stale_answer"},
                    )
                # The number is recorded on the row before ACS is asked to
                # delete it, and the delete runs after this transaction
                # commits (#640): no staff action waits on the row for an
                # ACS call, and no outcome of the delete (a refusal, a lost
                # answer, a crash) can lose the number.
                # ``_delete_unused_voucher`` takes it off once ACS confirms.
                metadata = shipment.metadata or {}
                orphans = list(metadata.get("orphan_vouchers") or [])
                orphans.append(voucher_no)
                metadata["orphan_vouchers"] = orphans
                shipment.metadata = metadata
                shipment.save(update_fields=["metadata"])
                unused_answer = True

            else:
                metadata = shipment.metadata or {}
                metadata.pop("mint_started_at", None)
                metadata.pop("unknown_request", None)
                # Clear any stale ``last_error`` from a prior failed
                # attempt so ops looking at the row don't mistake an old
                # error for the current state. Mirrors BoxNow's success
                # path which already nulls ``last_error`` (see
                # src/shipping_boxnow/services.py).
                metadata.pop("last_error", None)
                metadata["create_response"] = result
                metadata["create_request"] = audit_request
                metadata["multipart_vouchers"] = children

                # The answer came after another worker found this claim
                # expired and recorded the outcome as unknown: the answer
                # IS the outcome, so it ends that state.
                late_answer = shipment.voucher_request_unknown_at is not None
                if late_answer:
                    # Within the 100-character history column for any
                    # 20-character voucher number.
                    shipment._change_reason = (
                        f"A late answer saved voucher {voucher_no}; outcome no "
                        "longer unknown"
                    )
                shipment.voucher_no = voucher_no
                shipment.shipment_state = AcsShipmentState.NEW
                shipment.voucher_request_unknown_at = None
                shipment.voucher_request_held_at = None
                shipment.metadata = metadata
                # ``updated_at`` too: the erasure sweep reads a write to the
                # row by it (``AcsCarrier.orders_written_since``).
                shipment.save(
                    update_fields=[
                        "voucher_no",
                        "shipment_state",
                        "voucher_request_unknown_at",
                        "voucher_request_held_at",
                        "metadata",
                        "updated_at",
                    ]
                )
                cls._settle_unrecognised_vouchers(
                    [voucher_no, *children],
                    AcsUnrecognisedVoucherResolution.ADOPTED,
                    shipment=shipment,
                )

        if unused_answer:
            return cls._delete_unused_voucher(
                client, shipment, voucher_no, _voucher_pickup_date(params)
            )

        if late_answer:
            from order.models.history import OrderHistory

            OrderHistory.log_note(
                order=order,
                note=(
                    f"ACS voucher {voucher_no} saved from a late answer to "
                    "the voucher request of unknown outcome; nothing more "
                    "to check."
                ),
            )

        sent_notes = params.get("Delivery_Notes", "") or ""
        raw_notes_len = len(order.customer_notes or "")
        # ``notes_truncated`` derives from the post-sanitize length —
        # ``CourierNotes`` collapses whitespace runs before
        # truncating, so a raw note of 600 spaces sanitises to "" and
        # was NOT truncated even though raw_len > MAX. The sanitiser
        # caps at exactly MAX, so sent_len == MAX is the truncation
        # signal (a 500-char all-content note will be a benign
        # false-positive, but that's better than the false-negative
        # the raw comparison produced).
        logger.info(
            "create_voucher_for_order: voucher minted for order=%s "
            "shipment=%s voucher_no=%s",
            order.id,
            shipment.pk,
            voucher_no,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "acs",
                "phase": "phase3_minted",
                "voucher_no": voucher_no,
                "notes_chars_raw": raw_notes_len,
                "notes_chars_sent": len(sent_notes),
                "notes_truncated": len(sent_notes) >= DELIVERY_NOTES_MAX_LEN,
            },
        )

        order.add_tracking_info(voucher_no, "acs")
        cls._advance_pending_order_to_processing(order)
        return shipment

    @classmethod
    def _delete_unused_voucher(
        cls,
        client: AcsClient,
        shipment: AcsShipment,
        voucher_no: str,
        pickup_date: date,
    ) -> AcsShipment:
        """Delete at ACS a voucher of ours that no shipment uses, with no
        lock held and no transaction open: phase 4 of a mint whose answer
        no shipment uses, or the voucher a portal voucher replaced
        (:meth:`replace_voucher`).

        The caller has already recorded the number in
        ``metadata["orphan_vouchers"]`` and committed. Deleted: the number
        comes off that list under a short lock, and an open row ACS named
        for it is resolved as deleted. Not deleted, whatever the reason
        (ACS refused, its answer was lost, an error of ours): the number
        stays on the list and is recorded at once where staff look
        (``_keep_unrecognised_vouchers``), not only if a later refused
        pickup list happens to name it. A live, maybe billed, voucher is
        never forgotten either way.
        """
        extra = {
            "order_id": shipment.order_id,
            "shipment_pk": shipment.pk,
            "carrier": "acs",
            "voucher_no": voucher_no,
        }
        try:
            client.delete_voucher(voucher_no)
        except Exception as exc:
            # Not an ``AcsError``: ours to fix, so the traceback is kept.
            logger.error(
                "Failed to delete unused voucher %s for order=%s: %s — kept "
                "in shipment.metadata['orphan_vouchers'] for manual "
                "reconciliation.",
                voucher_no,
                shipment.order_id,
                exc,
                exc_info=not isinstance(exc, AcsError),
                extra={**extra, "phase": "phase4_delete_failed"},
            )
            # Best effort, like the pickup-list path: the number is
            # already on the shipment, so a failure here never fails a
            # mint whose outcome is saved.
            try:
                cls._keep_unrecognised_vouchers(
                    [voucher_no],
                    pickup_date,
                    source=AcsUnrecognisedVoucherSource.REFUSED_DELETE,
                    duplicate_of=shipment,
                )
            except Exception:
                logger.exception(
                    "Voucher %s that ACS did not delete (order=%s) could "
                    "not be recorded as a voucher matching no order; "
                    "delete it at ACS by hand.",
                    voucher_no,
                    shipment.order_id,
                    extra={**extra, "phase": "phase4_unused_record_failed"},
                )
            return AcsShipment.objects.get(pk=shipment.pk)

        with transaction.atomic():
            fresh = AcsShipment.objects.select_for_update().get(pk=shipment.pk)
            metadata = fresh.metadata or {}
            orphans = [
                number
                for number in metadata.get("orphan_vouchers") or []
                if number != voucher_no
            ]
            if orphans:
                metadata["orphan_vouchers"] = orphans
            else:
                metadata.pop("orphan_vouchers", None)
            fresh.metadata = metadata
            fresh.save(update_fields=["metadata"])
        cls._settle_unrecognised_vouchers(
            [voucher_no],
            AcsUnrecognisedVoucherResolution.DELETED,
            note="Deleted at ACS: a voucher of ours that no shipment uses.",
        )
        return fresh

    @classmethod
    def _record_last_error(
        cls,
        shipment: AcsShipment,
        request_params: dict[str, Any],
        exc: Exception,
    ) -> None:
        """Persist the failed request + ACS error to ``metadata['last_error']``.

        Without this, an ACS rejection like ``"Error fill data error"``
        is unactionable — the celery log carries only the message
        string, not the offending payload, so reproducing the bug
        requires re-running the offline payload-builder by hand
        (verified against order 57 on 2026-05-15: metadata had only
        ``mint_started_at``, the failing params were lost). Storing
        the params plus the raw ACS response on the shipment row gives
        admins everything needed for a post-mortem.
        """
        try:
            with transaction.atomic():
                # Full row fetch (no ``.only("metadata")``): django-money's
                # ``cod_amount`` descriptor reads from ``__dict__`` directly,
                # and the ``simple_history`` post-save hook snapshots every
                # field even when ``metadata`` is excluded — together they
                # raise ``KeyError: 'cod_amount'`` on a deferred-field
                # save. Verified against the v1.134.x CI run after the
                # initial ``.only("metadata")`` version of this method.
                fresh = AcsShipment.objects.select_for_update().get(
                    pk=shipment.pk
                )
                metadata = fresh.metadata or {}
                metadata["last_error"] = {
                    "occurred_at": timezone.now().isoformat(),
                    "error": str(exc),
                    "request_params": request_params,
                    "response": getattr(exc, "raw", None),
                }
                fresh.metadata = metadata
                # ``updated_at`` too: the erasure sweep reads a write to the
                # row by it (``AcsCarrier.orders_written_since``).
                fresh.save(update_fields=["metadata", "updated_at"])
        except Exception:
            logger.warning(
                "Failed to persist last_error for shipment=%s",
                shipment.pk,
                exc_info=True,
            )

    @staticmethod
    def _request_id(shipment: AcsShipment, claim: str | None) -> str:
        """A voucher request's identity for the store's voucher hold.

        Its mint claim is what tells one request for a shipment from the
        next; the claim is a timestamp, unique per shipment only, so the
        shipment goes with it.
        """
        return f"{shipment.pk}:{claim}"

    @staticmethod
    def _mark_voucher_request_held(shipment: AcsShipment) -> None:
        """Stamp a request the voucher hold kept from ACS, on a row the
        caller holds locked. The first stamp stays: it is how long the
        order has waited, and the order the held requests are sent in."""
        if shipment.voucher_request_held_at is None:
            shipment.voucher_request_held_at = timezone.now()
            shipment._change_reason = "Voucher request held: ACS is failing"
            shipment.save(update_fields=["voucher_request_held_at"])

    @staticmethod
    def _voucher_request_no_longer_held(
        shipment: AcsShipment, reason: str
    ) -> None:
        """Take a request out of the ones the sweep sends, on a row the
        caller holds locked: it no longer waits for ACS to answer again."""
        if shipment.voucher_request_held_at is not None:
            shipment.voucher_request_held_at = None
            shipment._change_reason = reason
            shipment.save(update_fields=["voucher_request_held_at"])

    @classmethod
    def _release_mint_claim(
        cls,
        shipment: AcsShipment,
        claim: str | None,
        *,
        held: bool | None = None,
    ) -> None:
        """Drop this request's own claim so a retry can proceed.

        Only ``claim``, the one this request took: when the row holds
        another request's (ours expired, staff requested again), that
        claim is the other request's and stays, or its on-time answer
        would look stale and be deleted at ACS.

        ``held`` settles the voucher hold's stamp in the same
        transaction: True for a request the hold kept from ACS, False
        for one ACS refused, that could not be built, or that something
        other than ACS answered while no hold is in force (it no longer
        waits for ACS). None leaves the stamp as it is: the request never
        reached ACS, or was answered by something that is not ACS while a
        hold is in force, so an order that was waiting still is. Like the
        claim, the
        stamp is this request's to settle only while the row holds its
        claim: once the claim was taken, a stamp on the row is a later
        request's (staff requested again and that one is held), and a
        stale answer must not take that order out of the sweep.

        Best effort — a failure here just means the next retry has to
        wait for the TTL to expire.
        """
        try:
            with transaction.atomic():
                # Full row fetch (no ``.only("metadata")``): see
                # ``_record_last_error`` for the rationale — the
                # deferred-field path raises ``KeyError: 'cod_amount'``
                # on save via django-money's descriptor + simple-history
                # snapshot. Latent bug verified against prod order 57
                # on 2026-05-15 where ``mint_started_at`` remained set
                # after a Phase 2 failure.
                fresh = AcsShipment.objects.select_for_update().get(
                    pk=shipment.pk
                )
                metadata = fresh.metadata or {}
                if metadata.get("mint_started_at") == claim:
                    metadata.pop("mint_started_at", None)
                    fresh.metadata = metadata
                    fresh.save(update_fields=["metadata"])
                    if held:
                        cls._mark_voucher_request_held(fresh)
                    elif held is False:
                        cls._voucher_request_no_longer_held(
                            fresh, "Held voucher request answered"
                        )
                elif metadata.get("mint_started_at") is not None:
                    logger.info(
                        "Not releasing another request's mint claim on "
                        "shipment=%s",
                        shipment.pk,
                        extra={
                            "shipment_pk": shipment.pk,
                            "carrier": "acs",
                            "phase": "phase2_stale_request_failed",
                        },
                    )
        except Exception:
            logger.warning(
                "Failed to release mint claim for shipment=%s — next retry "
                "will wait out the %ss TTL.",
                shipment.pk,
                cls._MINT_CLAIM_TTL_SECONDS,
                exc_info=True,
            )

    @classmethod
    def _claim_in_flight(
        cls, metadata: dict[str, Any] | None, key: str
    ) -> float | None:
        """Age in seconds of a live claim under ``key`` (inside its TTL),
        or ``None`` when no live claim is held."""
        age = _claim_age((metadata or {}).get(key))
        if age is not None and age < cls._MINT_CLAIM_TTL_SECONDS:
            return age
        return None

    @classmethod
    def _expired_claim_age(
        cls, order: Order, metadata: dict[str, Any]
    ) -> float | None:
        """Age in seconds of an expired mint claim, None without a claim.

        Raises :class:`AcsBusyError` while a claim is inside its TTL:
        another worker is minting, so Celery backs off instead of racing
        in.
        """
        age = _claim_age(metadata.get("mint_started_at"))
        if age is None:
            return None
        if age < cls._MINT_CLAIM_TTL_SECONDS:
            raise AcsBusyError(
                alias="ACS_Create_Voucher",
                error_message=(
                    f"Voucher mint already in progress for "
                    f"order={order.id} (started {age:.1f}s ago)."
                ),
            )
        return age

    @staticmethod
    def _claim_mint(
        order: Order, shipment: AcsShipment, metadata: dict[str, Any]
    ) -> None:
        """Stamp the mint claim and sync the COD amount, on a row the
        caller holds locked."""
        from shipping_acs.enum.charge_type import AcsChargeType

        update_fields = ["metadata"]
        metadata["mint_started_at"] = timezone.now().isoformat()
        shipment.metadata = metadata

        # The contract is COD-only, so the carrier sets
        # ``charge_type=COD`` for every voucher regardless of how the
        # order was paid. Sync ``cod_amount`` to the order total
        # ONLY for true COD pay-ways — online-paid orders (Viva,
        # Stripe) must keep ``cod_amount=0`` or the courier will
        # collect at the door a second time.
        pay_way = getattr(order, "pay_way", None)
        # ``COURIER_CASH`` only — see AcsCarrier.supported_settlements.
        # A locker-terminal pay-way must not sync a cod_amount onto
        # an ACS voucher; the money is collected by BoxNow, not by
        # the ACS courier at the door.
        is_cod_payway = bool(
            pay_way
            and PaySettlement(pay_way.settlement) == PaySettlement.COURIER_CASH
        )
        cod_synced = (
            is_cod_payway
            and shipment.charge_type == AcsChargeType.COD
            and (not shipment.cod_amount or shipment.cod_amount.amount == 0)
            and order.amount_due
            and order.amount_due.amount > 0
        )
        if cod_synced:
            shipment.cod_amount = order.amount_due
            update_fields.extend(["cod_amount", "cod_amount_currency"])

        shipment.save(update_fields=update_fields)

    @staticmethod
    def _outcome_is_known(exc: Exception) -> bool:
        """Whether a failed ``ACS_Create_Voucher`` certainly made no voucher.

        Known: ACS refused it (``ACSExecution_HasError``, p. 3; an HTTP
        4xx) or it never reached ACS (a connection never made, the
        request cap, the 403/406 the manual describes as rejections,
        p. 1-2). Unknown: :class:`AcsOutcomeUnknownError`, and any
        exception the client does not classify, because it escaped after
        the request may have left.
        """
        if isinstance(exc, AcsOutcomeUnknownError):
            return False
        return isinstance(exc, AcsAPIError)

    @staticmethod
    def _set_voucher_request_unknown(shipment: AcsShipment) -> None:
        """Record the unknown outcome on a row the caller holds locked.

        The mint claim goes with it: the state, not a TTL, now keeps
        every caller from sending another voucher request. The claim's
        value (the ``mint_started_at`` stamp ``_claim_mint`` wrote) stays
        as ``metadata["unknown_request"]``: the identity of the request
        whose outcome is unknown, so a late answer can tell its own
        request's state from a later one's (Phase 3 of
        :meth:`create_voucher_for_order`). None when no claim was held.
        """
        metadata = shipment.metadata or {}
        claim = metadata.pop("mint_started_at", None)
        if claim:
            metadata["unknown_request"] = claim
        else:
            metadata.pop("unknown_request", None)
        shipment.metadata = metadata
        shipment.voucher_request_unknown_at = timezone.now()
        # Staff's to resolve from here, never the sweep's to send.
        shipment.voucher_request_held_at = None
        shipment._change_reason = "Voucher request outcome unknown"
        shipment.save(
            update_fields=[
                "voucher_request_unknown_at",
                "voucher_request_held_at",
                "metadata",
            ]
        )

    @staticmethod
    def _forget_voucher_request_unknown(shipment: AcsShipment) -> None:
        """End the unknown state on a row the caller holds locked and will
        save with ``voucher_request_unknown_at`` and ``metadata``."""
        shipment.voucher_request_unknown_at = None
        metadata = shipment.metadata or {}
        metadata.pop("unknown_request", None)
        shipment.metadata = metadata

    @classmethod
    def _voucher_request_lost(
        cls,
        order: Order,
        shipment: AcsShipment,
        exc: Exception,
        claim: str | None,
    ) -> NoReturn:
        """Turn a voucher request of unknown outcome into the shipment's
        durable state, tell staff once, and stop the caller.

        Only while the row still holds this request's own claim. When its
        claim was taken (it expired and was recorded as unknown), the row
        is left as it is: marking it unknown again would hang a later
        request's claim on it, or re-open a check staff closed. Then:

        * that check is still open for this request: nothing more to say;
        * staff already resolved it (adopted, closed, requested again):
          they looked in the portal before this request landed there, so
          a voucher it may have made is known to nobody. Staff are told
          once, through the same note and alert with wording for this
          case. The claim is kept in ``metadata["late_unknown_alerted"]``
          under the row lock, so a retry never alerts twice. That is the
          honest maximum: with no voucher number there is nothing to put
          on the dashboard's list of vouchers matching no order, and the
          shipment's own state is not this request's to change.
        """
        late_after_resolution = False
        with transaction.atomic():
            fresh = AcsShipment.objects.select_for_update().get(pk=shipment.pk)
            metadata = fresh.metadata or {}
            ours = metadata.get("mint_started_at") == claim
            entered = (
                ours
                and fresh.voucher_request_unknown_at is None
                and not fresh.voucher_no
            )
            if entered:
                cls._set_voucher_request_unknown(fresh)
            elif not ours:
                still_open = (
                    fresh.voucher_request_unknown_at is not None
                    and metadata.get("unknown_request") == claim
                )
                alerted = list(metadata.get("late_unknown_alerted") or [])
                if claim and not still_open and claim not in alerted:
                    late_after_resolution = True
                    metadata["late_unknown_alerted"] = [*alerted, claim]
                    fresh.metadata = metadata
                    fresh.save(update_fields=["metadata"])
        # ACS just lost an answer, whichever request's it was: the
        # store's further requests wait.
        voucher_hold.record_unknown_outcome(
            str(exc), cls._request_id(shipment, claim)
        )
        if late_after_resolution:
            cls._alert_voucher_request_unknown(
                order.id, str(exc), after_resolution=True
            )
        if not ours:
            logger.error(
                "create_voucher_for_order: a voucher request for order=%s "
                "whose claim was already taken ended with an unknown "
                "outcome; its state was already recorded, the shipment is "
                "left as it is. Error: %s",
                order.id,
                exc,
                extra={
                    "order_id": order.id,
                    "shipment_pk": shipment.pk,
                    "carrier": "acs",
                    "phase": "phase2_stale_request_lost",
                },
            )
            raise AcsVoucherRequestUnknownError(
                f"The voucher request for order {order.id} has an unknown "
                f"outcome: {exc}"
            ) from exc
        logger.error(
            "create_voucher_for_order: the voucher request for order=%s "
            "shipment=%s has an unknown outcome — ACS may hold a voucher; "
            "no new request until staff resolve it. Error: %s",
            order.id,
            shipment.pk,
            exc,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "acs",
                "phase": "phase2_outcome_unknown",
            },
        )
        if entered:
            cls._alert_voucher_request_unknown(order.id, str(exc))
        raise AcsVoucherRequestUnknownError(
            f"The voucher request for order {order.id} has an unknown "
            f"outcome: {exc}"
        ) from exc

    @staticmethod
    def _alert_voucher_request_unknown(
        order_id: int, error: str, *, after_resolution: bool = False
    ) -> None:
        """Note the check on the order and email the store's operators.

        ``after_resolution``: a request sent before its check was
        resolved ended without an answer afterwards, so ACS may hold one
        more voucher that nothing records (see ``_voucher_request_lost``).
        Same channel, wording for that case.

        Best effort: neither failure may hide the state, which the
        dashboard counts whatever happens here.
        """
        from order.models.history import OrderHistory
        from order.models.order import Order

        try:
            order = Order.objects.filter(pk=order_id).first()
            if order is not None:
                OrderHistory.log_note(
                    order=order,
                    note=(
                        "A voucher request sent before the ACS voucher "
                        "check was resolved ended without an answer: "
                        f"{error.rstrip('.')}. ACS may hold one more "
                        "voucher for this order; check the ACS portal and "
                        "delete any voucher the order's ACS shipment does "
                        "not use."
                    )
                    if after_resolution
                    else (
                        f"ACS voucher request outcome unknown: {error.rstrip('.')}. ACS "
                        "may hold a voucher for this order, so none is "
                        "requested again. Check the ACS portal, then use "
                        "“Adopt ACS voucher” or “No voucher at ACS: request "
                        "again” on the order's ACS shipment."
                    ),
                )
        except Exception:
            logger.exception(
                "Could not note the unknown voucher request on order %s",
                order_id,
            )
        try:
            send_email(
                "ops.acs_voucher_request_unknown",
                VoucherRequestUnknown(
                    order_id=order_id,
                    error=error,
                    after_resolution=after_resolution,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the unknown voucher request alert for order %s",
                order_id,
            )

    @staticmethod
    def acs_answers_a_read() -> bool:
        """Whether ACS answers a read right now.

        ``ACS_Get_Pickup_Lists`` for today (manual, April 2026, p. 15-16):
        it writes nothing at ACS, needs no voucher of ours and is an alias
        the store's key already calls. Every alias is one URL, so an
        answer shows the endpoint, the key and the dispatcher work; it
        cannot show that ``ACS_Create_Voucher`` does, which is why the
        voucher hold then sends one request first.

        A day with no pickup list is an answer too, not an
        ``ACSExecution_HasError``: read from production on 2026-11-10
        (the real store, read only), the call returned OK with an empty
        list for that day, the day before, a Sunday and a date in the
        future. So a healthy ACS is never kept held by an empty day.
        """
        try:
            AcsClient().get_pickup_lists(
                pickup_date=timezone.localdate().isoformat()
            )
        except AcsError as exc:
            logger.warning("ACS did not answer a read: %s", exc)
            return False
        return True

    @classmethod
    def _build_create_voucher_params(
        cls,
        order: Order,
        shipment: AcsShipment,
        client: AcsClient,
    ) -> dict[str, Any]:
        """Translate Order + AcsShipment fields to the ACS payload."""
        from shipping_acs import config as acs_config
        from shipping_acs.enum.charge_type import AcsChargeType
        from shipping_acs.enum.cod_payment_way import AcsCodPaymentWay

        sender = tenant_site_name() or "GrooveShop"
        # ``Country.pk`` IS the alpha-2 code, so ``order.country_id`` is
        # already the string ACS wants — no lookup needed. Order
        # creation requires a country (``validate_shipping_address``),
        # so a missing one here means pre-migration data — refuse
        # rather than guess: ACS now (or eventually) ships to more than
        # one country, so there is no default to fall back to.
        if not order.country_id:
            raise AcsAPIError(
                alias="ACS_Create_Voucher",
                error_message=(
                    f"Order {order.id} has no country — cannot build an "
                    "ACS voucher without a destination."
                ),
            )
        country_code = order.country_id

        params: dict[str, Any] = {
            "Billing_Code": client.billing_code,
            "Pickup_Date": timezone.localdate().isoformat(),
            "Sender": sender,
            "Recipient_Name": _recipient_name(order),
            "Recipient_Address": order.street,
            "Recipient_Address_Number": order.street_number,
            "Recipient_Zipcode": _zipcode_for_acs(order, country_code),
            "Recipient_Region": order.city,
            "Recipient_Phone": _normalize_phone_for_acs(order.phone),
            "Recipient_Cell_Phone": _normalize_phone_for_acs(order.phone),
            "Recipient_Country": country_code,
            "Recipient_Email": order.email or "",
            "Charge_Type": shipment.charge_type,
            "Item_Quantity": shipment.item_quantity,
            "Weight": _kg_from_grams(shipment.weight_grams),
            "Reference_Key1": str(order.id),
            "Reference_Key2": str(order.uuid),
            "Language": acs_config.default_voucher_language(),
            # ACS prints ``Delivery_Notes`` on the voucher's
            # "Παρατηρήσεις" line — the customer's free-text checkout
            # note (e.g. "ring twice", "leave at the porter"). Captured
            # on ``Order.customer_notes`` at checkout and previously
            # dropped on the floor between Django and the carrier
            # (reported by the site owner 2026-05-16). Empty string
            # is fine — ACS renders nothing.
            "Delivery_Notes": _delivery_notes(order).sent,
        }

        if shipment.delivery_kind == ShippingKind.PICKUP_POINT:
            params["Acs_Station_Destination"] = (
                shipment.station_destination_external_id or ""
            )
            params["Acs_Station_Branch_Destination"] = (
                shipment.station_branch_destination or ""
            )

        if shipment.charge_type == AcsChargeType.COD:
            # ACS parses Cod_Ammount with the Greek locale: dot is the
            # thousands separator, comma is the decimal separator. So
            # "47.01" reads as 4701, which trips the 1500€ cash cap. Send
            # it as a comma-decimal string — always, even at 0,00. The
            # contract is COD-only so every voucher carries a
            # Cod_Ammount; online-paid orders ship at 0,00 so the
            # courier collects nothing on delivery.
            cod_decimal = (
                shipment.cod_amount.amount
                if shipment.cod_amount
                else Decimal(0)
            ).quantize(Decimal("0.01"))
            params["Cod_Ammount"] = format(cod_decimal, "f").replace(".", ",")
            # Per ACS PDF p.6: ``Cod_Payment_Way`` should be ``null``
            # when no cash is actually collected. For online-paid
            # orders our voucher is COD-with-zero (contract limitation);
            # sending ``0`` (cash) here tells the driver to collect €0
            # which they sometimes log as a confused PoD entry. Omit
            # the field entirely when the amount is zero.
            if cod_decimal > 0:
                params["Cod_Payment_Way"] = (
                    shipment.cod_payment_way
                    if shipment.cod_payment_way is not None
                    else AcsCodPaymentWay.CASH
                )

        if shipment.delivery_products:
            params["Acs_Delivery_Products"] = shipment.delivery_products

        return params

    # ------------------------------------------------------------------
    # Voucher cancellation
    # ------------------------------------------------------------------

    @staticmethod
    def can_cancel_voucher(shipment: AcsShipment) -> bool:
        """Whether ACS would still accept a cancel of this voucher.

        Local data only. Once the voucher is on an issued pickup list it
        is immutable at ACS (``ACS_Delete_Voucher`` refuses it); an
        already CANCELED voucher has nothing left to refuse. This is the
        one rule :meth:`cancel_voucher` enforces before it calls ACS and
        the order's ``canBeCanceled`` flag reads.
        """
        return (
            shipment.shipment_state == AcsShipmentState.CANCELED
            or shipment.pickup_list_id is None
        )

    @classmethod
    def cancel_voucher(
        cls,
        shipment: AcsShipment,
        *,
        reason: str = "",
    ) -> None:
        """Cancel a voucher when allowed by ACS rules.

        Three-phase design — mirrors create_voucher_for_order — so the
        ACS API call is never made while a Postgres transaction is open.
        With ``idle_in_transaction_session_timeout`` a slow ACS response
        would otherwise roll back the transaction AFTER ACS already
        cancelled the voucher, leaving local state inconsistent. That
        only holds with no transaction open around this call: an order
        cancel asks after its own has committed
        (``OrderLifecycleService.cancel_attached_shipment``).

        It locks the shipment alone and never writes the order
        (``shipping.locks``).

        Per PDF: ``ACS_Delete_Voucher`` only succeeds for vouchers not
        yet finalised in a pickup list — once issued, the voucher is
        immutable. Caller (admin endpoint) must pass a fresh row.
        """
        # ----- Phase 1: claim the row + guard against double-cancel -----
        with transaction.atomic():
            shipment = AcsShipment.objects.select_for_update().get(
                pk=shipment.pk
            )

            if shipment.shipment_state == AcsShipmentState.CANCELED:
                return  # idempotent

            if not cls.can_cancel_voucher(shipment):
                raise AcsAPIError(
                    alias="ACS_Delete_Voucher",
                    error_message=(
                        "Cannot cancel a voucher that is already in a "
                        "pickup list — contact ACS support to issue a "
                        "manual return instead."
                    ),
                )

            if not shipment.voucher_no:
                # Nothing to cancel on ACS side — mark locally and exit.
                shipment.shipment_state = AcsShipmentState.CANCELED
                shipment.cancel_requested_at = timezone.now()
                shipment.save(
                    update_fields=["shipment_state", "cancel_requested_at"]
                )
                return

            # Stamp cancel_started_at so a concurrent caller can detect an
            # in-progress cancel (same TTL as mint_started_at).
            metadata = shipment.metadata or {}
            age = cls._claim_in_flight(metadata, "cancel_started_at")
            if age is not None:
                raise AcsBusyError(
                    alias="ACS_Delete_Voucher",
                    error_message=(
                        f"Voucher cancel already in progress for "
                        f"shipment={shipment.pk} (started {age:.1f}s ago)."
                    ),
                )

            metadata["cancel_started_at"] = timezone.now().isoformat()
            shipment.metadata = metadata
            shipment.save(update_fields=["metadata"])

        voucher_no = shipment.voucher_no

        # ----- Phase 2: API call (no DB lock, no open transaction) -----
        try:
            AcsClient().delete_voucher(voucher_no)
        except Exception:
            # Release the claim so a retry can proceed without waiting out TTL.
            try:
                with transaction.atomic():
                    # Full row fetch (no ``.only("metadata")``): see
                    # ``_record_last_error`` for the rationale — the
                    # deferred-field path raises ``KeyError: 'cod_amount'``
                    # via django-money's descriptor inside simple-history's
                    # post-save snapshot, and the bare ``except`` below
                    # would swallow it as "failed to release cancel claim",
                    # leaving the claim set so every retry for the next
                    # ``_MINT_CLAIM_TTL_SECONDS`` raised AcsRetryableError
                    # instead of re-attempting the cancel.
                    fresh = AcsShipment.objects.select_for_update().get(
                        pk=shipment.pk
                    )
                    m = fresh.metadata or {}
                    m.pop("cancel_started_at", None)
                    fresh.metadata = m
                    fresh.save(update_fields=["metadata"])
            except Exception:
                logger.exception(
                    "cancel_voucher: failed to release cancel claim for "
                    "shipment=%s — retries will wait out the %ss TTL.",
                    shipment.pk,
                    cls._MINT_CLAIM_TTL_SECONDS,
                )
            raise

        # ----- Phase 3: persist (fresh atomic, brief lock) -----
        with transaction.atomic():
            shipment = AcsShipment.objects.select_for_update().get(
                pk=shipment.pk
            )
            metadata = shipment.metadata or {}
            metadata.pop("cancel_started_at", None)
            metadata["cancel_reason"] = reason
            shipment.shipment_state = AcsShipmentState.CANCELED
            shipment.cancel_requested_at = timezone.now()
            shipment.metadata = metadata
            # ``updated_at`` too: the erasure sweep reads a write to the
            # row by it (``AcsCarrier.orders_written_since``).
            shipment.save(
                update_fields=[
                    "shipment_state",
                    "cancel_requested_at",
                    "metadata",
                    "updated_at",
                ]
            )

    @classmethod
    def reset_shipment_for_remint(cls, shipment: AcsShipment) -> None:
        """Clear a CANCELED shipment's voucher so a fresh one can mint.

        ACS cancellation (``ACS_Delete_Voucher``) leaves ``voucher_no``
        set and the state CANCELED, and ``create_voucher_for_order``
        short-circuits on any non-empty ``voucher_no`` — so a
        cancelled-before-pickup order could never be re-shipped (a
        one-way dead end). Per the ACS Web Services docs a deleted
        voucher can be freely re-created ("if vouchers need to be
        reissued ... delete these vouchers, and then run again the pickup
        list" — acscourier.net), and ``Reference_Key1`` is a plain
        reference, not a unique key. This preserves the old voucher
        number in metadata history, clears ``voucher_no``, and resets the
        state to PENDING_CREATION; the normal mint path then issues a
        fresh voucher.

        Refuses unless the shipment is CANCELED and not already in a
        pickup list (an issued manifest is immutable).

        Also refuses while a voucher request is in flight (a mint claim
        younger than its TTL: the shipment was canceled while the request
        was out). Before #634 the reset dropped that claim, the request's
        answer was saved and the re-mint stopped at it; after #634 such an
        answer is stale and deleted at ACS, so if ACS then refused the
        re-mint the order would be left with no voucher. Waiting for the
        claim keeps the answer and never makes a second voucher. An
        expired claim becomes the unknown state (alerted), as any later
        mint would make it; that state is committed and the reset itself
        is refused with :class:`AcsVoucherRequestUnknownError`, so no
        re-mint is queued. Staff resolve it from the shipment.
        """
        with transaction.atomic():
            shipment = AcsShipment.objects.select_for_update().get(
                pk=shipment.pk
            )
            if shipment.shipment_state != AcsShipmentState.CANCELED:
                raise AcsAPIError(
                    alias="reset_for_remint",
                    error_message=(
                        "Only a CANCELED shipment can be reset for re-mint "
                        f"(shipment={shipment.pk} is "
                        f"{shipment.shipment_state})."
                    ),
                )
            if shipment.pickup_list_id is not None:
                raise AcsAPIError(
                    alias="reset_for_remint",
                    error_message=(
                        "Cannot reset a shipment already finalised in a "
                        "pickup list."
                    ),
                )
            # A mint may be out for this shipment (it was canceled while
            # the request was in flight). Dropping a live claim would make
            # that request's good answer stale (deleted at ACS in Phase 3),
            # and if ACS then refused the re-mint the order would have no
            # voucher; keeping it and re-minting would make two. So: wait
            # for a live claim to end, and an expired one is what any
            # later mint would make of it, an unknown outcome.
            claim_age = _claim_age(
                (shipment.metadata or {}).get("mint_started_at")
            )
            if (
                claim_age is not None
                and claim_age < cls._MINT_CLAIM_TTL_SECONDS
            ):
                raise AcsAPIError(
                    alias="reset_for_remint",
                    error_message=(
                        "A voucher request for this shipment is in progress; "
                        "try again in a few minutes."
                    ),
                )
            # The claim expired with no voucher: the request may have
            # reached ACS. Record that (it is true whatever the reset
            # does), then refuse: resetting would let a re-mint be queued
            # that the mint refuses at once, while staff are told one is
            # under way.
            became_unknown = claim_age is not None and not shipment.voucher_no
            if became_unknown:
                cls._set_voucher_request_unknown(shipment)
            else:
                cls._reset_locked(shipment)
        # Outside the atomic block, so the refusal below cannot roll the
        # recorded state back; alerted once, like every entry into it.
        if became_unknown:
            message = _stale_claim_message(claim_age or 0.0)
            cls._alert_voucher_request_unknown(shipment.order_id, message)
            raise AcsVoucherRequestUnknownError(message)

    @staticmethod
    def _reset_locked(shipment: AcsShipment) -> None:
        """The reset itself, on a row the caller holds locked."""
        metadata = shipment.metadata or {}
        if shipment.voucher_no:
            metadata.setdefault("previous_vouchers", []).append(
                shipment.voucher_no
            )
        metadata.pop("mint_started_at", None)
        metadata.pop("cancel_started_at", None)

        previous_voucher = shipment.voucher_no
        # A real voucher ended any earlier request of unknown outcome,
        # so a flag left beside it is stale and would refuse every
        # mint. Without a voucher the flag stays: the shipment was
        # canceled before staff resolved the lost request, ACS may
        # still hold that voucher, and both resolutions (adopt,
        # request again) remain open.
        if previous_voucher:
            AcsService._forget_voucher_request_unknown(shipment)
        shipment.voucher_no = None
        shipment.shipment_state = AcsShipmentState.PENDING_CREATION
        shipment.cancel_requested_at = None
        shipment.metadata = metadata
        shipment._change_reason = "Reset for re-mint via admin"
        shipment.save(
            update_fields=[
                "voucher_no",
                "voucher_request_unknown_at",
                "shipment_state",
                "cancel_requested_at",
                "metadata",
            ]
        )
        logger.info(
            "reset_shipment_for_remint: shipment=%s (order=%s) reset "
            "PENDING_CREATION; previous voucher %s archived to "
            "metadata.previous_vouchers — ready to re-mint",
            shipment.pk,
            shipment.order_id,
            previous_voucher,
        )

    # ------------------------------------------------------------------
    # Vouchers to check: a lost voucher request, a voucher matching no
    # shipment
    # ------------------------------------------------------------------

    @staticmethod
    def _require_voucher_request_unknown(
        shipment: AcsShipment, *, order_needs_a_voucher: bool
    ) -> None:
        """Refuse unless the shipment's voucher request has an unknown
        outcome and the order needs a voucher (adopt, request again) or
        no longer needs one (close); the order is ``shipment.order``."""
        from shipping_acs.attention import needs_no_voucher

        if shipment.voucher_no or shipment.voucher_request_unknown_at is None:
            raise AcsVoucherResolutionError(
                gettext(
                    "Only a shipment whose voucher request has an unknown "
                    "outcome can be resolved this way."
                )
            )
        if order_needs_a_voucher and needs_no_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Order #%(order)s no longer needs a voucher (the order "
                    "or its shipment is canceled). Use “No voucher needed: "
                    "close”; if ACS holds the lost voucher, delete it there."
                )
                % {"order": shipment.order_id}
            )
        if not order_needs_a_voucher and not needs_no_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Order #%(order)s still needs its voucher: adopt the one "
                    "ACS holds, or request again."
                )
                % {"order": shipment.order_id}
            )

    @staticmethod
    def _voucher_held_by_a_shipment(
        voucher_no: str, *, other_than: int | None = None
    ) -> bool:
        """Whether a shipment carries the number: as its voucher, a child
        of it, a voucher it had before a re-mint or portal replace, or a
        duplicate its own mint made (``metadata`` keys of
        ``create_voucher_for_order``, ``reset_shipment_for_remint`` and
        ``replace_voucher``)."""
        held = (
            Q(voucher_no=voucher_no)
            | Q(metadata__multipart_vouchers__contains=[voucher_no])
            | Q(metadata__previous_vouchers__contains=[voucher_no])
            | Q(metadata__orphan_vouchers__contains=[voucher_no])
            | Q(
                metadata__replaced_vouchers__contains=[
                    {"voucher_no": voucher_no}
                ]
            )
            | Q(
                metadata__replaced_vouchers__contains=[
                    {"multipart_vouchers": [voucher_no]}
                ]
            )
        )
        return AcsShipment.objects.filter(held).exclude(pk=other_than).exists()

    @staticmethod
    def _duplicate_voucher_error(voucher_no: str) -> AcsVoucherResolutionError:
        return AcsVoucherResolutionError(
            gettext("Voucher %(voucher)s already belongs to another shipment.")
            % {"voucher": voucher_no}
        )

    @classmethod
    def _refuse_a_voucher_held_elsewhere(
        cls, voucher_no: str, shipment_pk: int
    ) -> None:
        if cls._voucher_held_by_a_shipment(voucher_no, other_than=shipment_pk):
            raise cls._duplicate_voucher_error(voucher_no)

    @staticmethod
    def _fetch_multipart_vouchers(
        client: AcsClient,
        voucher_no: str,
        *,
        item_quantity: int,
    ) -> list[str]:
        """Fetch multipart child vouchers when ``item_quantity > 1``."""
        if item_quantity <= 1:
            return []
        try:
            return client.get_multipart_vouchers(voucher_no)
        except AcsAPIError as exc:
            logger.warning(
                "ACS_Get_Multipart_Vouchers failed for voucher %s: %s",
                voucher_no,
                exc,
            )
            return []

    @staticmethod
    def _recipient_sent(shipment: AcsShipment) -> str:
        """The ``Recipient_Name`` the lost request carried.

        The order's name may be edited after the request; ACS holds what
        was sent. Read from the request recorded with the failure
        (``metadata["last_error"]``), else from the call history
        (``AcsApiCall``), else, when the request was never recorded (a
        worker that stopped mid-request), from the order as it is. A name
        edited since then therefore fails the comparison and asks for a
        hand confirmation; it never turns into an automatic yes on its
        own.
        """
        from shipping_acs.models import AcsApiCall

        recorded = ((shipment.metadata or {}).get("last_error") or {}).get(
            "request_params"
        ) or {}
        if recorded.get("Recipient_Name"):
            return str(recorded["Recipient_Name"])
        call = (
            AcsApiCall.objects.filter(
                alias="ACS_Create_Voucher", order_id=shipment.order_id
            )
            .order_by("-created_at", "-id")
            .first()
        )
        sent = ((call.request_params if call else None) or {}).get(
            "Recipient_Name"
        )
        return str(sent) if sent else _recipient_name(shipment.order)

    @classmethod
    def _confirm_voucher_at_acs(
        cls,
        client: AcsClient,
        shipment: AcsShipment,
        voucher_no: str,
        *,
        confirmed_by_hand: str,
        same_recipient_candidates: QuerySet[AcsShipment],
    ) -> str:
        """Which answer confirms that the voucher is this order's.

        First ACS must hold the voucher for the store: a row from
        ``ACS_Trackingsummary`` (manual, April 2026, p. 18-19), or an
        open row ACS named on a refused pickup list (p. 14). One
        exception: a number recorded on THIS shipment as our own unused
        voucher that ACS refused to delete. Our own record is then the
        evidence, and a hand confirmation is still required. Nothing
        else overrides it.

        Then it must be this order's, and the only automatic yes is the
        summary's ``recipient`` equal to the ``Recipient_Name`` the lost
        request sent (:meth:`_recipient_sent`), without accents, case or
        extra spaces, when no other shipment in
        ``same_recipient_candidates`` sent the same name (two orders for
        one person: the name cannot tell them apart). The manual
        documents no format for ``recipient``: its example response is
        "ενδεικτικό" and every personal value in it is masked
        (``"recipient": "XXXXXXXXXX"``, like the request's own
        credentials). Everything else (a different or masked name, a
        summary without a recipient, a voucher known only from a refused
        pickup list, which says nothing of WHICH order, or a name another
        candidate order shares) needs a staff member's written
        confirmation (``confirmed_by_hand``), recorded on the order.
        """
        try:
            summary = client.tracking_summary(voucher_no)
        except AcsRetryableError:
            raise
        except AcsAPIError:
            summary = {}
        # Only ACS naming it is evidence; a row we recorded because ACS
        # refused our own delete says nothing about what ACS holds.
        named_by_acs = AcsUnrecognisedVoucher.objects.filter(
            voucher_no=voucher_no,
            resolved_at__isnull=True,
            source=AcsUnrecognisedVoucherSource.PICKUP_LIST,
        ).exists()
        # Our own unused voucher from THIS shipment that ACS would not
        # delete: our record says ACS holds it even when its tracking
        # summary has nothing, but nothing compares its recipient, so
        # staff confirm it by hand. For any other number the refusal
        # below stands.
        our_undeletable = AcsUnrecognisedVoucher.objects.filter(
            voucher_no=voucher_no,
            resolved_at__isnull=True,
            source=AcsUnrecognisedVoucherSource.REFUSED_DELETE,
            duplicate_of=shipment,
        ).exists()
        if not summary and our_undeletable:
            if confirmed_by_hand.strip():
                return "staff"
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s is our own unused voucher for this "
                    "order that ACS would not delete, and ACS's tracking "
                    "has nothing to compare. If the ACS portal shows it for "
                    "this order, try again and write how you confirmed it."
                )
                % {"voucher": voucher_no}
            )
        if not summary and not named_by_acs:
            raise AcsVoucherResolutionError(
                gettext(
                    "ACS does not report voucher %(voucher)s for this store. "
                    "Check the number in the ACS portal."
                )
                % {"voucher": voucher_no}
            )
        if confirmed_by_hand.strip():
            return "staff"

        reported = str((summary or {}).get("recipient") or "")
        sent = _comparable(cls._recipient_sent(shipment))
        if not reported:
            raise AcsVoucherResolutionError(
                gettext(
                    "ACS gives no recipient for voucher %(voucher)s, so "
                    "nothing ties it to this order. If you checked in the "
                    "ACS portal that it is this order's parcel, try again "
                    "and write how you confirmed it."
                )
                % {"voucher": voucher_no}
            )
        if _comparable(reported) != sent:
            raise AcsVoucherResolutionError(
                gettext(
                    "ACS reports voucher %(voucher)s for “%(recipient)s”, "
                    "which does not match the recipient the voucher request "
                    "sent. If you checked in the ACS portal that it is this "
                    "order's parcel, try again and write how you confirmed "
                    "it."
                )
                % {"voucher": voucher_no, "recipient": reported}
            )
        twins = sorted(
            other.order_id
            for other in same_recipient_candidates.exclude(
                pk=shipment.pk
            ).select_related("order")
            if _comparable(cls._recipient_sent(other)) == sent
        )
        if twins:
            raise AcsVoucherResolutionError(
                gettext(
                    "Order %(orders)s also has a shipment for the same "
                    "recipient, so the name cannot tell which order voucher "
                    "%(voucher)s is for. If you checked in the ACS portal "
                    "that it is this order's parcel, try again and write how "
                    "you confirmed it."
                )
                % {
                    "voucher": voucher_no,
                    "orders": ", ".join(f"#{n}" for n in twins),
                }
            )
        return TRACKING_SUMMARY_ALIAS

    @classmethod
    def adopt_voucher(
        cls,
        shipment: AcsShipment,
        voucher_no: str,
        *,
        user: Any,
        confirmed_by_hand: str = "",
    ) -> AcsShipment:
        """Give a shipment the voucher ACS made for its lost request.

        Staff found the voucher in the ACS portal. The number must belong
        to no other shipment, and it must be confirmed as this order's
        (:meth:`_confirm_voucher_at_acs`: by ACS, or by staff by hand). No second voucher request is
        sent. Every check is repeated under the shipment's row lock, and
        a concurrent adopt of the same number is answered with the same
        refusal, never an ``IntegrityError``.
        """
        from order.models.history import OrderHistory
        from shipping_acs.attention import voucher_requests_waiting

        voucher_no = voucher_no.strip()
        current = AcsShipment.objects.select_related("order").get(
            pk=shipment.pk
        )
        cls._require_voucher_request_unknown(
            current, order_needs_a_voucher=True
        )
        cls._refuse_a_voucher_held_elsewhere(voucher_no, current.pk)

        client = AcsClient()
        confirmed_by = cls._confirm_voucher_at_acs(
            client,
            current,
            voucher_no,
            confirmed_by_hand=confirmed_by_hand,
            same_recipient_candidates=voucher_requests_waiting(),
        )

        children = cls._fetch_multipart_vouchers(
            client, voucher_no, item_quantity=current.item_quantity
        )

        try:
            with transaction.atomic():
                fresh = lock_with_order(
                    AcsShipment.objects.filter(pk=shipment.pk)
                )
                cls._require_voucher_request_unknown(
                    fresh, order_needs_a_voucher=True
                )
                cls._refuse_a_voucher_held_elsewhere(voucher_no, fresh.pk)
                metadata = fresh.metadata or {}
                metadata.pop("last_error", None)
                metadata["multipart_vouchers"] = children
                metadata["adopted_voucher"] = {
                    "voucher_no": voucher_no,
                    "adopted_at": timezone.now().isoformat(),
                    "adopted_by_id": staff_id(user),
                    "confirmed_by": confirmed_by,
                }
                fresh.voucher_no = voucher_no
                fresh.shipment_state = AcsShipmentState.NEW
                fresh.metadata = metadata
                cls._forget_voucher_request_unknown(fresh)
                fresh._change_reason = (
                    f"Voucher {voucher_no} adopted after a voucher request "
                    "of unknown outcome"
                )
                fresh.save(
                    update_fields=[
                        "voucher_no",
                        "shipment_state",
                        "voucher_request_unknown_at",
                        "metadata",
                    ]
                )
                cls._settle_unrecognised_vouchers(
                    [voucher_no, *children],
                    AcsUnrecognisedVoucherResolution.ADOPTED,
                    shipment=fresh,
                    user=user,
                )
                order = fresh.order
                OrderHistory.log_note(
                    order=order,
                    note=(
                        f"ACS voucher {voucher_no} adopted by staff for the "
                        "voucher request of unknown outcome; no new voucher "
                        "was requested."
                        + (
                            f" Confirmed by hand: {confirmed_by_hand.strip()}"
                            if confirmed_by == "staff"
                            else ""
                        )
                    ),
                )
                order.add_tracking_info(voucher_no, "acs")
        except IntegrityError as exc:
            # Another shipment saved the number after the check above
            # (``voucher_no`` is unique).
            raise cls._duplicate_voucher_error(voucher_no) from exc

        cls._advance_pending_order_to_processing(order)
        return fresh

    @classmethod
    def _require_replaceable_voucher(
        cls, shipment: AcsShipment, voucher_no: str
    ) -> None:
        """Refuse unless ``shipment`` holds a replaceable voucher and
        ``voucher_no`` can replace it."""
        from shipping_acs.attention import needs_no_voucher

        if not voucher_no:
            raise AcsVoucherResolutionError(
                gettext("Enter the portal voucher number.")
            )
        if not shipment.voucher_no:
            raise AcsVoucherResolutionError(
                gettext(
                    "This shipment has no voucher to replace yet. Wait for "
                    "the voucher to be issued, or use “Adopt ACS voucher” if "
                    "its voucher request has an unknown outcome."
                )
            )
        if shipment.shipment_state == AcsShipmentState.CANCELED:
            raise AcsVoucherResolutionError(
                gettext(
                    "This shipment is canceled, so its voucher cannot be "
                    "replaced. Use “Issue ACS voucher now” if the order still "
                    "needs a voucher."
                )
            )
        if not cls.can_cancel_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s is already on a pickup list, so ACS "
                    "can no longer delete it. Contact ACS support if the "
                    "parcel left under another voucher."
                )
                % {"voucher": shipment.voucher_no}
            )
        if (
            shipment.shipment_state != AcsShipmentState.NEW
            or shipment.last_event_at is not None
        ):
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s has already moved at ACS, so it "
                    "cannot be replaced. Contact ACS support if the parcel "
                    "left under another voucher."
                )
                % {"voucher": shipment.voucher_no}
            )
        if needs_no_voucher(shipment):
            raise AcsVoucherResolutionError(
                gettext(
                    "Order #%(order)s no longer needs a voucher (the order "
                    "is canceled or refunded). Cancel the existing voucher "
                    "instead."
                )
                % {"order": shipment.order_id}
            )
        if (
            cls._claim_in_flight(shipment.metadata, "mint_started_at")
            is not None
            or cls._claim_in_flight(shipment.metadata, "cancel_started_at")
            is not None
        ):
            raise AcsVoucherResolutionError(
                gettext(
                    "A voucher request or cancellation for this shipment is "
                    "already in progress. Try again in a few minutes."
                )
            )
        if voucher_no == shipment.voucher_no:
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s is already on this shipment. Enter "
                    "the portal voucher number instead."
                )
                % {"voucher": voucher_no}
            )
        metadata = shipment.metadata or {}
        retired: set[str] = {
            str(n) for n in (metadata.get("orphan_vouchers") or []) if n
        }
        for record in metadata.get("replaced_vouchers") or []:
            if not isinstance(record, dict):
                continue
            if record.get("voucher_no"):
                retired.add(str(record["voucher_no"]))
            for child in record.get("multipart_vouchers") or []:
                if child:
                    retired.add(str(child))
        if voucher_no in retired:
            raise AcsVoucherResolutionError(
                gettext(
                    "Voucher %(voucher)s was already retired from this "
                    "shipment and cannot be used again."
                )
                % {"voucher": voucher_no}
            )
        cls._refuse_a_voucher_held_elsewhere(voucher_no, shipment.pk)

    @classmethod
    def replace_voucher(
        cls,
        shipment: AcsShipment,
        voucher_no: str,
        *,
        user: Any,
        confirmed_by_hand: str = "",
    ) -> AcsShipment:
        """Replace a shipment's unused voucher with one staff made in the ACS
        portal.

        Allowed only while our own voucher is unused (state is ``NEW``, no
        tracking movement yet, not on a pickup list, order still needs a
        voucher, no mint or cancel claim in flight). Every check runs before
        any ACS call and again under :func:`lock_with_order`, which also
        refuses if ``voucher_no`` changed between the two phases. The swap
        commits first with our replaced number recorded on
        ``metadata["orphan_vouchers"]`` and appended to
        ``metadata["replaced_vouchers"]``, resetting the poll schedule and
        ``stale_alert_sent`` so the portal voucher starts fresh, and updating
        the order's tracking number and note in the same transaction; only
        after the commit is ACS asked to delete our old voucher through
        :meth:`_delete_unused_voucher`, so a refused delete never fails the
        replace and records the old number as ``REFUSED_DELETE`` for staff.
        """
        from order.models.history import OrderHistory
        from shipping_acs.attention import (
            needs_no_voucher_q,
            voucher_request_unknown_q,
        )

        voucher_no = voucher_no.strip()
        current = AcsShipment.objects.select_related("order").get(
            pk=shipment.pk
        )
        cls._require_replaceable_voucher(current, voucher_no)
        expected_voucher_no = current.voucher_no

        client = AcsClient()
        same_recipient_candidates = (
            AcsShipment.objects.real()
            .filter(
                voucher_request_unknown_q()
                | Q(
                    shipment_state__in=[
                        AcsShipmentState.NEW,
                        AcsShipmentState.PENDING_CREATION,
                    ],
                    pickup_list__isnull=True,
                )
            )
            .exclude(needs_no_voucher_q())
        )
        confirmed_by = cls._confirm_voucher_at_acs(
            client,
            current,
            voucher_no,
            confirmed_by_hand=confirmed_by_hand,
            same_recipient_candidates=same_recipient_candidates,
        )
        children = cls._fetch_multipart_vouchers(
            client, voucher_no, item_quantity=current.item_quantity
        )

        try:
            with transaction.atomic():
                fresh = lock_with_order(
                    AcsShipment.objects.filter(pk=shipment.pk)
                )
                if fresh.voucher_no != expected_voucher_no:
                    raise AcsVoucherResolutionError(
                        gettext(
                            "The shipment's voucher changed while you were "
                            "replacing it; reload the page and try again."
                        )
                    )
                cls._require_replaceable_voucher(fresh, voucher_no)
                our_number = fresh.voucher_no
                assert our_number is not None
                metadata = fresh.metadata or {}
                pickup_date = _voucher_pickup_date(
                    metadata.get("create_request") or {}
                )
                metadata.pop("last_error", None)
                orphans = list(metadata.get("orphan_vouchers") or [])
                if our_number not in orphans:
                    orphans.append(our_number)
                metadata["orphan_vouchers"] = orphans
                replaced_vouchers = list(
                    metadata.get("replaced_vouchers") or []
                )
                replaced_vouchers.append(
                    {
                        "voucher_no": our_number,
                        # Deleting the main voucher at ACS deletes its children
                        # too (ACS manual, ACS_Delete_Voucher), but until it does
                        # they are ours and this order's.
                        "multipart_vouchers": list(
                            metadata.get("multipart_vouchers") or []
                        ),
                        "replaced_at": timezone.now().isoformat(),
                        "replaced_by_id": staff_id(user),
                        "confirmed_by": confirmed_by,
                    }
                )
                metadata["replaced_vouchers"] = replaced_vouchers
                metadata["multipart_vouchers"] = children
                fresh.voucher_no = voucher_no
                fresh.shipment_state = AcsShipmentState.NEW
                fresh.last_polled_at = None
                fresh.next_poll_at = None
                fresh.tracking_unknown_since = None
                fresh.stale_alert_sent = False
                fresh.metadata = metadata
                fresh._change_reason = (
                    f"Replaced voucher {our_number} with portal voucher "
                    f"{voucher_no}"
                )
                fresh.save(
                    update_fields=[
                        "voucher_no",
                        "shipment_state",
                        "last_polled_at",
                        "next_poll_at",
                        "tracking_unknown_since",
                        "stale_alert_sent",
                        "metadata",
                        "updated_at",
                    ]
                )
                cls._settle_unrecognised_vouchers(
                    [voucher_no, *children],
                    AcsUnrecognisedVoucherResolution.ADOPTED,
                    shipment=fresh,
                    user=user,
                )
                OrderHistory.log_note(
                    order=fresh.order,
                    note=(
                        f"ACS voucher {our_number} replaced by staff with "
                        f"portal voucher {voucher_no}."
                        + (
                            f" Confirmed by hand: {confirmed_by_hand.strip()}"
                            if confirmed_by == "staff"
                            else ""
                        )
                    ),
                )
                fresh.order.add_tracking_info(voucher_no, "acs")
        except IntegrityError as exc:
            raise cls._duplicate_voucher_error(voucher_no) from exc

        return cls._delete_unused_voucher(
            client, fresh, our_number, pickup_date
        )

    @staticmethod
    def _settle_unrecognised_vouchers(
        numbers: Iterable[str],
        resolution: AcsUnrecognisedVoucherResolution,
        *,
        shipment: AcsShipment | None = None,
        user: Any = None,
        note: str = "",
    ) -> None:
        """Resolve the open rows ACS named for numbers our own code has
        now accounted for: a shipment saved them, staff adopted them, or
        a mint deleted its duplicate at ACS."""
        AcsUnrecognisedVoucher.objects.filter(
            voucher_no__in=list(numbers), resolved_at__isnull=True
        ).update(
            resolved_at=timezone.now(),
            resolution=resolution,
            resolved_by_id=staff_id(user),
            resolution_note=note,
            shipment=shipment,
        )

    @classmethod
    def _record_expired_claims(cls) -> None:
        """Turn every mint claim past its TTL into the unknown state.

        A claim older than its TTL with no voucher means a request that
        may still be waiting on ACS (or a worker that stopped after
        sending it). Its answer could be any voucher ACS names, so before
        a voucher is judged unrecognised or deleted it becomes a waiting
        order, alerted once, exactly as the next mint attempt would make
        it.
        """
        stamps = AcsShipment.objects.filter(
            voucher_no__isnull=True, metadata__has_key="mint_started_at"
        ).values_list("pk", "metadata__mint_started_at")
        for pk, stamp in stamps:
            age = _claim_age(stamp)
            if age is None or age < cls._MINT_CLAIM_TTL_SECONDS:
                continue
            with transaction.atomic():
                fresh = AcsShipment.objects.select_for_update().get(pk=pk)
                age = _claim_age((fresh.metadata or {}).get("mint_started_at"))
                entered = (
                    age is not None
                    and age >= cls._MINT_CLAIM_TTL_SECONDS
                    and not fresh.voucher_no
                    and fresh.voucher_request_unknown_at is None
                )
                if entered:
                    cls._set_voucher_request_unknown(fresh)
            if entered and age is not None:
                cls._alert_voucher_request_unknown(
                    fresh.order_id, _stale_claim_message(age)
                )

    @classmethod
    def _mint_in_flight(cls) -> bool:
        """Whether a voucher request of this store may be between its POST
        and its save: a mint claim younger than its TTL.

        ACS can name such a voucher on a refused pickup list before the
        mint has stored its number, so until the claim ends a number ACS
        names cannot be called unrecognised, nor deleted.
        """
        stamps = AcsShipment.objects.filter(
            voucher_no__isnull=True, metadata__has_key="mint_started_at"
        ).values_list("metadata__mint_started_at", flat=True)
        return any(
            age is not None and age < cls._MINT_CLAIM_TTL_SECONDS
            for age in map(_claim_age, stamps)
        )

    @classmethod
    def request_voucher_again(
        cls, shipment: AcsShipment, *, user: Any, note: str
    ) -> None:
        """Staff checked ACS and found no voucher: request one again.

        Clears the unknown outcome and queues the mint task once, after
        the commit; the mint takes a fresh claim as usual.
        """
        from order.models.history import OrderHistory
        from shipping_acs.tasks import create_acs_voucher_for_order

        with transaction.atomic():
            fresh = lock_with_order(AcsShipment.objects.filter(pk=shipment.pk))
            cls._require_voucher_request_unknown(
                fresh, order_needs_a_voucher=True
            )
            cls._forget_voucher_request_unknown(fresh)
            # The staff note goes on the order note only: the history
            # column is short and the staging anonymiser keeps its text
            # (``Kind.TEXT``), while a note's ``note`` key is replaced.
            fresh._change_reason = "Voucher requested again by staff"
            fresh.save(update_fields=["voucher_request_unknown_at", "metadata"])
            OrderHistory.log_note(
                order=fresh.order,
                note=(
                    "Staff found no ACS voucher for the voucher request of "
                    f"unknown outcome and requested a new one: {note}"
                ),
            )
            dispatch_on_commit(create_acs_voucher_for_order, [fresh.order_id])
        logger.info(
            "request_voucher_again: shipment=%s order=%s by staff=%s",
            fresh.pk,
            fresh.order_id,
            staff_id(user),
        )

    @classmethod
    def close_voucher_request(
        cls, shipment: AcsShipment, *, user: Any, note: str
    ) -> None:
        """End a voucher request of unknown outcome for an order that no
        longer needs a voucher (the shipment retired, the order canceled
        or refunded), without minting anything.

        ACS may still hold the lost voucher, so the note says what staff
        did about it (deleted in the ACS portal, found nothing, ...); it
        is kept on the shipment's history and the order.
        """
        from order.models.history import OrderHistory

        if not note.strip():
            raise AcsVoucherResolutionError(
                gettext("Write what you checked at ACS.")
            )
        with transaction.atomic():
            fresh = lock_with_order(AcsShipment.objects.filter(pk=shipment.pk))
            cls._require_voucher_request_unknown(
                fresh, order_needs_a_voucher=False
            )
            cls._forget_voucher_request_unknown(fresh)
            # The note goes on the order note only (see request_voucher_again).
            fresh._change_reason = "Voucher check closed: no voucher needed"
            fresh.save(update_fields=["voucher_request_unknown_at", "metadata"])
            OrderHistory.log_note(
                order=fresh.order,
                note=(
                    "Voucher request of unknown outcome closed by staff; the "
                    f"order needs no voucher: {note.strip()}"
                ),
            )
        logger.info(
            "close_voucher_request: shipment=%s order=%s by staff=%s",
            fresh.pk,
            fresh.order_id,
            staff_id(user),
        )

    @classmethod
    def vouchers_matching_no_shipment(cls, numbers: Iterable[str]) -> list[str]:
        """The numbers that are neither a shipment's voucher nor a child
        voucher of one (``metadata["multipart_vouchers"]``), sorted.

        None while a mint of the store is in flight
        (:meth:`_mint_in_flight`): ACS may be naming the voucher it just
        made for us, so the run defers and the next one decides.
        """
        wanted = {str(number).strip() for number in numbers} - {""}
        if not wanted:
            return []
        if cls._mint_in_flight():
            logger.info(
                "ACS named voucher(s) %s while a voucher request is in "
                "flight; not judged until it is saved.",
                sorted(wanted),
            )
            return []
        known = set(
            AcsShipment.objects.filter(voucher_no__in=wanted).values_list(
                "voucher_no", flat=True
            )
        )
        return sorted(
            number
            for number in wanted - known
            if not AcsShipment.objects.filter(
                metadata__multipart_vouchers__contains=[number]
            ).exists()
        )

    @classmethod
    def _raise_unrecognised_vouchers(
        cls, named: Iterable[str], pickup_date: date
    ) -> None:
        """Keep the vouchers ACS named that match no shipment, and tell
        staff about each the first time. Never raises: the pickup-list
        run it follows has already happened at ACS."""
        try:
            cls._record_expired_claims()
            unrecognised = cls.vouchers_matching_no_shipment(named)
            if not unrecognised:
                return
            first_time = cls._keep_unrecognised_vouchers(
                unrecognised,
                pickup_date,
                source=AcsUnrecognisedVoucherSource.PICKUP_LIST,
            )
            logger.warning(
                "ACS named voucher(s) matching no shipment on the pickup "
                "list of %s: %s (first time: %s)",
                pickup_date,
                unrecognised,
                first_time,
            )
            if first_time:
                send_email(
                    "ops.acs_unrecognised_vouchers",
                    UnrecognisedVouchers(
                        vouchers=first_time, pickup_date=pickup_date
                    ),
                )
        except Exception:
            logger.exception(
                "Could not record the vouchers ACS named for %s", pickup_date
            )

    @staticmethod
    def _keep_unrecognised_vouchers(
        numbers: list[str],
        pickup_date: date,
        *,
        source: AcsUnrecognisedVoucherSource,
        duplicate_of: AcsShipment | None = None,
    ) -> list[str]:
        """Record vouchers ACS holds that no shipment uses, one row per
        number whoever finds it first (a refused pickup list, or our own
        delete ACS refused), and return the numbers recorded now for the
        first time. Counted by ``attention.unrecognised_vouchers``.

        The more specific fact wins, never the other way round: when our
        own refused delete meets a row a pickup list made, the row learns
        that it is our unused voucher and which shipment it came from. A
        row staff had marked CHECKED is reopened then: they judged it
        without knowing it is ours and that ACS will not delete it, so it
        may be a live, billed voucher nobody is acting on. A row resolved
        as ADOPTED is reopened too: a later replace retired it and ACS
        refused to delete it, so no shipment uses it now. A row resolved
        as DELETED (dead at ACS, which is why our delete is refused now)
        keeps its resolution and gains the link only.
        """
        now = timezone.now()
        first_time: list[str] = []
        with transaction.atomic():
            for voucher_no in numbers:
                row, created = AcsUnrecognisedVoucher.objects.get_or_create(
                    voucher_no=voucher_no,
                    defaults={
                        "pickup_date": pickup_date,
                        "first_seen_at": now,
                        "last_seen_at": now,
                        "source": source,
                        "duplicate_of": duplicate_of,
                    },
                )
                if created:
                    first_time.append(voucher_no)
                elif source == AcsUnrecognisedVoucherSource.REFUSED_DELETE:
                    row.source = source
                    row.duplicate_of = duplicate_of
                    if row.resolution in (
                        AcsUnrecognisedVoucherResolution.CHECKED,
                        AcsUnrecognisedVoucherResolution.ADOPTED,
                    ):
                        row.resolved_at = None
                        row.resolution = ""
                        row.resolved_by_id = None
                        row.shipment = None
                    row.save(
                        update_fields=[
                            "source",
                            "duplicate_of",
                            "resolved_at",
                            "resolution",
                            "resolved_by_id",
                            "shipment",
                            "updated_at",
                        ]
                    )
            AcsUnrecognisedVoucher.objects.filter(
                voucher_no__in=numbers
            ).update(last_seen_at=now)
        return first_time

    @staticmethod
    def _open_unrecognised_voucher(
        row: AcsUnrecognisedVoucher,
    ) -> AcsUnrecognisedVoucher:
        fresh = AcsUnrecognisedVoucher.objects.get(pk=row.pk)
        if fresh.resolved_at is not None:
            raise AcsVoucherResolutionError(
                gettext("Voucher %(voucher)s is already resolved.")
                % {"voucher": fresh.voucher_no}
            )
        return fresh

    @classmethod
    def delete_unrecognised_voucher(
        cls, row: AcsUnrecognisedVoucher, *, user: Any, note: str
    ) -> None:
        """Delete at ACS a voucher that matches no shipment.

        ``ACS_Delete_Voucher`` works only while the voucher is on no
        pickup list (manual, April 2026, p. 11-12); ACS's refusal is
        raised as is and the row stays open. ``note`` (why staff delete
        it) is kept on the row.

        Why no store-wide lock around the ACS call (the call stays outside
        any transaction, as every ACS call here): ACS gives every create a
        new number, so the voucher being deleted can only be the answer of
        a request already sent when the checks below run. Every such
        request is visible then: a mint claim younger than its TTL (in
        flight: refused), a claim past its TTL (turned into a waiting
        order first by :meth:`_record_expired_claims`: refused), or a
        recorded unknown outcome (a waiting order: refused). A request
        sent after the checks cannot return this number, so a lock would
        only delay the store's mints without closing any case.
        """
        from shipping_acs.attention import voucher_requests_waiting

        cls._record_expired_claims()
        with transaction.atomic():
            # The row lock serialises two deletes of the same row.
            fresh = AcsUnrecognisedVoucher.objects.select_for_update().get(
                pk=row.pk
            )
            if fresh.resolved_at is not None:
                raise AcsVoucherResolutionError(
                    gettext("Voucher %(voucher)s is already resolved.")
                    % {"voucher": fresh.voucher_no}
                )
            # A shipment's own live voucher (or a child of it) is never
            # deleted from here. Its recorded duplicates and earlier
            # vouchers (``orphan_vouchers``, ``previous_vouchers``) may
            # be: they are exactly what should go.
            if AcsShipment.objects.filter(
                Q(voucher_no=fresh.voucher_no)
                | Q(metadata__multipart_vouchers__contains=[fresh.voucher_no])
            ).exists():
                raise AcsVoucherResolutionError(
                    gettext(
                        "Voucher %(voucher)s now belongs to a shipment: "
                        "cancel it from that shipment instead."
                    )
                    % {"voucher": fresh.voucher_no}
                )
            if cls._mint_in_flight():
                raise AcsVoucherResolutionError(
                    gettext(
                        "A voucher request is in progress and voucher "
                        "%(voucher)s may be its answer. Try again in a few "
                        "minutes."
                    )
                    % {"voucher": fresh.voucher_no}
                )
            # The voucher may be the only copy of a waiting order's lost
            # voucher, and a delete cannot be undone (an order whose
            # voucher is gone at ACS cannot adopt it). Staff resolve the
            # waiting orders first. An order that no longer needs a
            # voucher (retired shipment, canceled order) does not hold
            # this back: its lost voucher, if any, is one to delete.
            waiting = sorted(
                voucher_requests_waiting().values_list("order_id", flat=True)
            )
            if waiting:
                raise AcsVoucherResolutionError(
                    gettext(
                        "Voucher %(voucher)s may be the lost voucher of order "
                        "%(orders)s, whose voucher request has an unknown "
                        "outcome. Resolve that first: adopt the voucher from "
                        "the order's ACS shipment if it is the order's, or "
                        "request again if not."
                    )
                    % {
                        "voucher": fresh.voucher_no,
                        "orders": ", ".join(f"#{n}" for n in waiting),
                    }
                )
        AcsClient().delete_voucher(fresh.voucher_no)
        AcsUnrecognisedVoucher.objects.filter(
            pk=fresh.pk, resolved_at__isnull=True
        ).update(
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.DELETED,
            resolved_by_id=staff_id(user),
            resolution_note=note,
        )

    @classmethod
    def mark_unrecognised_voucher_checked(
        cls, row: AcsUnrecognisedVoucher, *, user: Any, note: str
    ) -> None:
        """Staff know the voucher (made in ACS's portal, already handled):
        stop counting it, keeping why."""
        fresh = cls._open_unrecognised_voucher(row)
        AcsUnrecognisedVoucher.objects.filter(
            pk=fresh.pk, resolved_at__isnull=True
        ).update(
            resolved_at=timezone.now(),
            resolution=AcsUnrecognisedVoucherResolution.CHECKED,
            resolved_by_id=staff_id(user),
            resolution_note=note,
        )

    # ------------------------------------------------------------------
    # Daily pickup list (manifest)
    # ------------------------------------------------------------------

    @classmethod
    def issue_daily_pickup_list(
        cls,
        *,
        pickup_date: date | None = None,
        billing_code: str | None = None,
        issued_by_id: int | None = None,
    ) -> AcsPickupList | None:
        """Single-flight wrapper around :meth:`_issue_pickup_list_unlocked`.

        This is invoked from BOTH the Mon–Fri beat task
        (``issue_daily_acs_pickup_list``) AND the admin "issue now" view
        (``AcsPickupListIssueView``), so two invocations can race — each
        reads the same candidates (Phase 1) and both call
        ``ACS_Issue_Pickup_List`` (Phase 2), double-issuing the manifest
        at ACS; the loser's Phase-3 ``AcsPickupList`` INSERT then either
        lands a spurious empty list or trips the unique ``pickup_list_no``
        constraint with an uncaught ``IntegrityError``. A Redis
        ``cache.add`` mutex (atomic SET NX) makes the issue single-flight
        cluster-wide — mirrors ``poll_acs_tracking_batch``. The loser
        skips and returns ``None``. DummyCache in tests always "acquires",
        so tests are unaffected; the short TTL auto-releases if a worker
        dies mid-issue.
        """
        from django.core.cache import cache

        lock_key = "acs:pickup_list:lock"
        lock_ttl = 5 * 60
        if not cache.add(lock_key, 1, lock_ttl):
            logger.info(
                "issue_daily_pickup_list: another run holds the lock — "
                "skipping to avoid a double-issue."
            )
            return None
        try:
            return cls._issue_pickup_list_unlocked(
                pickup_date=pickup_date,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
            )
        finally:
            cache.delete(lock_key)

    @classmethod
    def _issue_pickup_list_unlocked(
        cls,
        *,
        pickup_date: date | None = None,
        billing_code: str | None = None,
        issued_by_id: int | None = None,
    ) -> AcsPickupList | None:
        """Run :meth:`_attempt_pickup_list` and record the attempt.

        Every outcome leaves an :class:`AcsPickupListRun`, so "why was no
        pickup list issued on date X" is answered by the database: the
        beat task and the admin "issue now" action both land here.
        """
        the_date = pickup_date or timezone.localdate()
        trace = _PickupRunTrace(the_date, issued_by_id=issued_by_id)
        try:
            result = cls._attempt_pickup_list(
                pickup_date=the_date,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
                trace=trace,
            )
        except AcsUnprintedVouchersError as exc:
            trace.finish(
                AcsPickupListRunOutcome.BLOCKED_UNPRINTED_SILENT
                if trace.silent
                else AcsPickupListRunOutcome.BLOCKED_UNPRINTED,
                error_message=exc.error_message,
            )
            raise
        except Exception as exc:
            trace.finish(AcsPickupListRunOutcome.ERROR, error_message=str(exc))
            raise
        finally:
            # The voucher numbers ACS itself named as unprinted. One that
            # is no shipment's voucher was dropped here before #622.
            cls._raise_unrecognised_vouchers(trace.unprinted_acs, the_date)
        if result is None:
            trace.finish(AcsPickupListRunOutcome.NOTHING_TO_ISSUE)
        else:
            trace.finish(
                AcsPickupListRunOutcome.ADOPTED
                if trace.adopted
                else AcsPickupListRunOutcome.ISSUED,
                pickup_list=result,
            )
        return result

    @classmethod
    def _attempt_pickup_list(
        cls,
        *,
        pickup_date: date,
        billing_code: str | None,
        issued_by_id: int | None,
        trace: _PickupRunTrace,
    ) -> AcsPickupList | None:
        """Finalise the day's vouchers via ``ACS_Issue_Pickup_List``.

        Three-phase design — same shape as ``create_voucher_for_order``
        — so the ACS API call is never made while a Postgres row lock
        is held. With ``idle_in_transaction_session_timeout=10000`` a
        slow ACS response would otherwise abort the transaction
        AFTER ACS has already issued the manifest, leaving the courier
        with a list and us with nothing.

        Phase 1 — read candidates (no lock; the linkage we write back
                  uses the candidate IDs, not these row references).
        Phase 2 — call ACS_Issue_Pickup_List with no transaction open.
        Phase 3 — short atomic block: re-confirm candidates with
                  ``select_for_update``, create the pickup list row,
                  bulk-update shipments. The lock duration here is
                  bounded by an INSERT and an UPDATE — sub-second.

        Returns the created :class:`AcsPickupList` or ``None`` when no
        candidate shipments are eligible (idempotent on re-run).
        """
        the_date = pickup_date

        # --- Phase 1: collect candidates, no lock ---
        candidate_rows = list(
            AcsShipment.objects.real()
            .filter(
                voucher_no__isnull=False,
                pickup_list__isnull=True,
                shipment_state=AcsShipmentState.NEW,
            )
            .values_list(
                "id",
                "voucher_no",
                "label_printed_at",
                "order_id",
                "created_at",
                "last_event_at",
                "metadata",
            )
        )
        candidates = [row[0] for row in candidate_rows]
        trace.candidate_vouchers = [row[1] for row in candidate_rows]
        if not candidates:
            logger.info(
                "issue_daily_pickup_list: no candidate shipments for %s",
                the_date,
            )
            return None

        # Advisory pre-flight: ACS is the authority on what "printed"
        # means (a label printed from their portal never reaches us), so
        # this never blocks the call — it just puts the likely reason for
        # a rejection in the log BEFORE ACS returns it.
        unprinted_locally = [row[1] for row in candidate_rows if row[2] is None]
        trace.unprinted_local = unprinted_locally
        if unprinted_locally:
            logger.warning(
                "issue_daily_pickup_list: %s of %s candidate voucher(s) have "
                "no local label_printed_at for %s — ACS rejects a pickup "
                "list containing unprinted vouchers: %s",
                len(unprinted_locally),
                len(candidates),
                the_date,
                unprinted_locally,
            )

        # --- Phase 2: ACS API call, outside any transaction ---
        client = AcsClient()
        result = client.issue_pickup_list(pickup_date=the_date.isoformat())

        pickup_list_no = (result.get("PickupList_No") or "").strip()
        trace.unprinted_acs = list(result.get("Unprinted_Vouchers") or [])
        trace.acs_message = (result.get("Error_Message") or "").strip()
        if not pickup_list_no:
            # Past the candidate guard above there ARE vouchers waiting,
            # so ACS declining to return a PickupList_No is a FAILURE —
            # never "nothing to issue". The manual documents exactly two
            # shapes for this call (URL in ``shipping_acs.client``): a
            # PickupList_No on success, or null + Unprinted_Found > 0
            # with Error_Message and the offending numbers in the table.
            # Treating anything else as a no-op logged one INFO line,
            # returned SUCCESS to Celery, and left the courier with no
            # manifest for 14 days while 8 parcels sat uncollected
            # (silent on 2026-08-27/28/31 and 09-02; only 09-01 raised).
            # ...but ACS may have created the manifest anyway and
            # simply not echoed the number back. Observed in prod on
            # 2026-09-02: THIS call created list 9803819281 over two
            # vouchers at 16:30:01.793 and answered without a
            # PickupList_No. Believing the response left the manifest
            # invisible to us — no row, no shipment linkage — while ACS
            # considered those parcels listed and refused to even print
            # their labels ("Δεν επιτρέπεται εκτύπωση voucher μετά την
            # έκδοση λίστας παραλαβής"). So ask ACS what it actually
            # holds for the date before calling this a failure.
            recovered = cls._adopt_pickup_lists_from_acs(
                client,
                the_date,
                candidates=candidates,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
                issue_response=result,
            )
            if recovered is not None:
                trace.adopted = True
                return recovered

            unprinted_count = result.get("Unprinted_Found")
            unprinted_vouchers = result.get("Unprinted_Vouchers") or []
            acs_message = (result.get("Error_Message") or "").strip()
            # Name the candidates, don't just count them. ACS can refuse
            # with Unprinted_Found=0 and an empty Error_Message — it did
            # on 2026-09-10 and 09-11 — and then the count alone says
            # nothing about WHICH parcel is holding up the manifest.
            # Finding that out meant re-running this query by hand
            # against production; the log should simply carry it.
            blocked = [
                f"{voucher_no} (order #{order_id})"
                for _id, voucher_no, _printed, order_id, _at, _ev, _md in (
                    candidate_rows
                )
            ]

            # An "empty day" is not a failure. This call takes a DATE and
            # no voucher list — ACS picks the vouchers itself, scoped by
            # Pickup_Date, so vouchers minted on earlier days are simply
            # not eligible (Phase 3 below records the same finding: on
            # 2026-09-02 it listed 2 of 9 candidates). The manual
            # documents a null PickupList_No with Unprinted_Found=0 and
            # an empty Error_Message as exactly that: nothing eligible
            # for the date.
            #
            # Our candidate query is therefore only a pre-flight. When
            # every row it returns is a voucher ACS will never collect —
            # no tracking event at all, older than the staleness
            # threshold — ACS is right and we have nothing to issue.
            # Raising there cost two business days of red Celery tasks
            # over a single dead voucher (#162, minted 2026-09-01) while
            # no parcel was actually waiting. Those rows are already
            # reported by ``check_stale_acs_shipments``, which is the
            # task that owns them; this one just declines to duplicate
            # the alarm. A single live candidate still makes it a
            # failure, because then something WAS waiting.
            #
            # ``created_at`` dates the ROW, not the voucher, and
            # ``reset_shipment_for_remint`` leaves it alone — so a
            # cancelled order re-minted today keeps an old created_at,
            # and if its previous voucher never scanned it would look
            # dead the moment it was issued. That reset does record
            # ``metadata["previous_vouchers"]``, so a re-minted row is
            # never classified dead and its refusals stay loud. (The
            # honest model is a voucher_minted_at column, which would
            # also fix the same created_at fallback in
            # check_stale_acs_shipments; this guard needs no migration
            # and covers rows that were re-minted before it existed.)
            stale_days = getattr(settings, "ACS_STALE_SHIPMENT_DAYS", 3)
            stale_cutoff = timezone.now() - timedelta(days=stale_days)
            dead = [
                f"{voucher_no} (order #{order_id})"
                for (
                    _id,
                    voucher_no,
                    _printed,
                    order_id,
                    created_at,
                    ev_at,
                    metadata,
                ) in candidate_rows
                if ev_at is None
                and created_at < stale_cutoff
                and not (metadata or {}).get("previous_vouchers")
            ]
            if len(dead) == len(candidate_rows) and not unprinted_count:
                logger.warning(
                    "ACS_Issue_Pickup_List had nothing eligible for date=%s: "
                    "all %s candidate voucher(s) %s are dead (no tracking "
                    "event, older than %s days). Not a failure — no parcel "
                    "is waiting. check_stale_acs_shipments reports these.",
                    the_date,
                    len(dead),
                    dead,
                    stale_days,
                )
                return None
            if unprinted_count or unprinted_vouchers:
                # The documented refusal (the ACS manual,
                # ACS_Issue_Pickup_List: ``PickupList_No: null`` with
                # ``Unprinted_Found > 0`` and the voucher numbers in the
                # table rows). A normal business outcome with one fix —
                # print the named labels and issue again — so it gets
                # its own type for the task to report, not a failure.
                logger.warning(
                    "ACS_Issue_Pickup_List refused date=%s: %s unprinted "
                    "voucher(s) %s among candidates %s: %r",
                    the_date,
                    unprinted_count,
                    unprinted_vouchers,
                    blocked,
                    acs_message,
                )
                raise AcsUnprintedVouchersError(
                    alias="ACS_Issue_Pickup_List",
                    error_message=acs_message
                    or f"ACS rejected {unprinted_count} unprinted voucher(s).",
                    raw=result,
                )
            if len(unprinted_locally) == len(candidate_rows):
                trace.silent = True
                # The same refusal, answered silently. Observed in prod
                # (voucher 9818420312 on 2026-10-22 / 10-23, voucher
                # 9819787972 on 10-27 / 10-28): the first run named the
                # unprinted voucher (the documented shape above); when it
                # stayed unprinted into a later day ACS stopped naming it
                # and answered ``PickupList_No: null``, ``Unprinted_Found:
                # 0``, no message, no table. Reconciliation above found no
                # manifest, and every candidate is unprinted on our side,
                # so the cause is known and has the same single fix. Name
                # our own unprinted vouchers in the response the task
                # reads. One locally printed candidate would make the
                # silence unexplained, so that case falls through to the
                # ERROR below.
                logger.warning(
                    "ACS_Issue_Pickup_List issued no list for date=%s and "
                    "did not name the unprinted voucher(s); every candidate "
                    "is unprinted locally, treating it as the unprinted "
                    "refusal: %s",
                    the_date,
                    unprinted_locally,
                )
                raise AcsUnprintedVouchersError(
                    alias="ACS_Issue_Pickup_List",
                    error_message=acs_message,
                    raw={**result, "Unprinted_Vouchers": unprinted_locally},
                )
            logger.error(
                "ACS_Issue_Pickup_List issued no list for date=%s with %s "
                "candidate voucher(s) %s: unprinted_found=%s "
                "unprinted_vouchers=%s error_message=%r raw=%r",
                the_date,
                len(candidates),
                blocked,
                unprinted_count,
                unprinted_vouchers,
                acs_message,
                result,
            )
            if not acs_message:
                acs_message = (
                    f"ACS returned no PickupList_No for {the_date} with "
                    f"{len(candidates)} candidate voucher(s)."
                )
            raise AcsAPIError(
                alias="ACS_Issue_Pickup_List",
                error_message=acs_message,
                raw=result,
            )

        # --- Phase 3: persist atomically; re-confirm under lock ---
        # Link only what ACS actually put on the manifest. ACS scopes the
        # list by Pickup_Date, so vouchers minted on earlier days are
        # simply not covered: on 2026-09-02 it listed 2 of the 9
        # candidates. Linking every candidate would file seven parcels
        # under a manifest the courier never received them on, and would
        # hide them from the next run, which is the one that could still
        # get them collected.
        listed = cls._vouchers_on_list(client, pickup_list_no, the_date)
        if listed is None:
            logger.warning(
                "Could not read the membership of manifest %s — linking all "
                "%s candidate(s); verify in the ACS portal.",
                pickup_list_no,
                len(candidates),
            )
            shipment_ids = candidates
        else:
            shipment_ids = list(
                AcsShipment.objects.filter(
                    id__in=candidates, voucher_no__in=listed
                ).values_list("id", flat=True)
            )
            left_behind = len(candidates) - len(shipment_ids)
            if left_behind:
                logger.warning(
                    "ACS manifest %s covers %s of %s candidate voucher(s) "
                    "for %s — %s still unlisted and will not be collected "
                    "until a list is issued for their own pickup date.",
                    pickup_list_no,
                    len(shipment_ids),
                    len(candidates),
                    the_date,
                    left_behind,
                )

        return cls._link_pickup_list(
            pickup_list_no=pickup_list_no,
            shipment_ids=shipment_ids,
            listed_vouchers=listed,
            billing_code=billing_code,
            issued_by_id=issued_by_id,
            metadata={"issue_response": result, "acs_vouchers": listed},
        )

    @classmethod
    def _vouchers_on_list(
        cls, client: AcsClient, pickup_list_no: str, the_date: date
    ) -> list[str] | None:
        """Voucher numbers ACS reports on ``pickup_list_no``.

        ``None`` means the question could not be answered — callers must
        treat that as "unknown", never as "empty", or they would unlink
        a manifest's entire contents on a transient ACS error.
        """
        try:
            return client.get_pickup_list_vouchers(
                pickup_list_no=pickup_list_no,
                pickup_date=the_date.isoformat(),
            )
        except AcsError:
            logger.exception(
                "ACS_Pickup_List_Display_Voucher failed for list %s",
                pickup_list_no,
            )
            return None

    @classmethod
    def _link_pickup_list(
        cls,
        *,
        pickup_list_no: str,
        shipment_ids: list[int],
        listed_vouchers: list[str] | None,
        billing_code: str | None,
        issued_by_id: int | None,
        metadata: dict,
    ) -> AcsPickupList:
        """Persist one manifest and attach the shipments it covers.

        Re-confirms membership under ``select_for_update`` (still on no
        pickup list, and still holding one of ``listed_vouchers`` when
        ACS reported them) so a concurrent run cannot double-link a
        shipment and a concurrent replace cannot attach a shipment whose
        voucher moved off the manifest. Keyed on the unique
        ``pickup_list_no`` so adopting a manifest we already know about
        is idempotent.
        """
        from tenant.credentials import acs_credentials

        billing = billing_code or acs_credentials()["billing_code"]
        with transaction.atomic():
            candidates_qs = AcsShipment.objects.select_for_update().filter(
                id__in=shipment_ids, pickup_list__isnull=True
            )
            if listed_vouchers is not None:
                candidates_qs = candidates_qs.filter(
                    voucher_no__in=listed_vouchers
                )
            confirmed = list(candidates_qs.values_list("id", flat=True))
            pickup_list, created = AcsPickupList.objects.get_or_create(
                pickup_list_no=pickup_list_no,
                defaults={
                    "issued_at": timezone.now(),
                    "issued_by_id": issued_by_id,
                    "billing_code": billing,
                    "voucher_count": len(confirmed),
                    "metadata": metadata,
                },
            )
            if confirmed:
                AcsShipment.objects.filter(id__in=confirmed).update(
                    pickup_list=pickup_list
                )
                if not created:
                    pickup_list.voucher_count += len(confirmed)
                    pickup_list.save(
                        update_fields=["voucher_count", "updated_at"]
                    )

        return pickup_list

    @classmethod
    def _adopt_pickup_lists_from_acs(
        cls,
        client: AcsClient,
        the_date: date,
        *,
        candidates: list[int],
        billing_code: str | None,
        issued_by_id: int | None,
        issue_response: dict,
    ) -> AcsPickupList | None:
        """Adopt a manifest ACS holds but did not report back.

        Returns the newest manifest adopted, or ``None`` when ACS has
        none for the date — in which case the caller is right to treat
        the issue as failed. Never raises: a reconciliation that cannot
        reach ACS must not mask the original failure.
        """
        try:
            lists = client.get_pickup_lists(pickup_date=the_date.isoformat())
        except AcsError:
            logger.exception(
                "ACS_Get_Pickup_Lists failed while reconciling %s", the_date
            )
            return None

        adopted: AcsPickupList | None = None
        for row in lists:
            number = str(row.get("PickupList_No") or "").strip()
            if not number:
                continue
            vouchers = cls._vouchers_on_list(client, number, the_date)
            if vouchers is None:
                continue
            shipment_ids = list(
                AcsShipment.objects.filter(
                    id__in=candidates, voucher_no__in=vouchers
                ).values_list("id", flat=True)
            )
            logger.warning(
                "Adopted ACS pickup list %s for %s that the issue response "
                "did not report: acs_vouchers=%s linking=%s shipment(s)",
                number,
                the_date,
                vouchers,
                len(shipment_ids),
            )
            adopted = cls._link_pickup_list(
                pickup_list_no=number,
                shipment_ids=shipment_ids,
                listed_vouchers=vouchers,
                billing_code=billing_code,
                issued_by_id=issued_by_id,
                metadata={
                    "issue_response": issue_response,
                    "adopted_from": "ACS_Get_Pickup_Lists",
                    "acs_vouchers": vouchers,
                },
            )
        return adopted

    # ------------------------------------------------------------------
    # Tracking poll
    # ------------------------------------------------------------------

    @classmethod
    def poll_shipment_tracking(cls, shipment: AcsShipment) -> AcsShipment:
        """Refresh tracking state + events for ``shipment``.

        Calls ``ACS_Trackingsummary`` for the snapshot and
        ``ACS_TrackingDetails`` for the history; idempotent via
        ``event_fingerprint``. Always updates ``last_polled_at`` and
        schedules the next poll (``next_poll_at``,
        ``shipping_acs.poll_schedule``): next run once ACS knows the
        voucher, backing off while it answers that it does not
        (``tracking_unknown_since``).

        ``shipment_state`` follows ACS, which reports the parcel's
        CURRENT leg rather than a monotonic sequence — only the terminal
        states (DELIVERED / RETURNED / CANCELED / LOST) are one-way, and
        a non-terminal state can legitimately move backwards when a
        delivery attempt fails. This docstring used to claim "forward
        transitions only", which was never true and is the reason the
        arrival notification was written as an edge trigger; see
        ``_maybe_notify_arrival``.

        The two ACS HTTP calls happen with **no DB transaction open
        and no row lock held** — under
        ``idle_in_transaction_session_timeout=10000ms`` a slow ACS
        response would otherwise abort the txn and lose the
        ``next_poll_at`` update, causing the shipment to be
        re-selected on the next batch and waste API budget.
        """
        # --- Phase 1: short read, no lock ---
        try:
            shipment = AcsShipment.objects.select_related("order").get(
                pk=shipment.pk
            )
        except AcsShipment.DoesNotExist:
            return shipment

        if not shipment.voucher_no:
            with transaction.atomic():
                AcsShipment.objects.filter(pk=shipment.pk).update(
                    last_polled_at=timezone.now()
                )
            shipment.refresh_from_db()
            return shipment

        polled_voucher = shipment.voucher_no

        # --- Phase 2: ACS API calls, outside any transaction ---
        client = AcsClient()
        summary = client.tracking_summary(polled_voucher)
        details = client.tracking_details(polled_voucher)

        # --- Phase 3: persist atomically ---
        with transaction.atomic():
            shipment = lock_with_order(
                AcsShipment.objects.filter(pk=shipment.pk)
            )
            if shipment.voucher_no != polled_voucher:
                logger.info(
                    "poll_shipment_tracking: shipment=%s voucher changed "
                    "from %s to %s during poll — skipping stale answer.",
                    shipment.pk,
                    polled_voucher,
                    shipment.voucher_no,
                )
                return shipment

            old_state = AcsShipmentState(shipment.shipment_state)
            new_state = AcsShipmentState.from_tracking_summary(
                summary, current=old_state
            )
            if new_state == AcsShipmentState.NEW and _has_left_sender(details):
                new_state = AcsShipmentState.IN_TRANSIT

            # Event upsert via fingerprint
            latest_event_at: datetime | None = shipment.last_event_at
            for row in details:
                event_time_raw = row.get("checkpoint_date_time")
                event_time = parse_datetime(event_time_raw or "")
                if event_time is None:
                    continue
                if event_time.tzinfo is None:
                    event_time = timezone.make_aware(event_time)

                action = (row.get("checkpoint_action") or "").strip()
                location = (row.get("checkpoint_location") or "").strip()
                notes = (row.get("checkpoint_notes") or "").strip()
                fingerprint = _event_fingerprint(
                    shipment_id=shipment.id,
                    event_time=event_time.isoformat(),
                    action=action,
                    location=location,
                    notes=notes,
                )
                AcsTrackingEvent.objects.update_or_create(
                    event_fingerprint=fingerprint,
                    defaults={
                        "shipment": shipment,
                        "event_time": event_time,
                        "checkpoint_action": action[:255],
                        "checkpoint_location": location[:255],
                        "notes": (row.get("checkpoint_notes") or "")[:5000],
                        "raw_payload": row,
                    },
                )
                if latest_event_at is None or event_time > latest_event_at:
                    latest_event_at = event_time

            delivery_date = parse_datetime(summary.get("delivery_date") or "")
            if delivery_date and delivery_date.tzinfo is None:
                delivery_date = timezone.make_aware(delivery_date)

            now = timezone.now()
            if summary or details:
                shipment.tracking_unknown_since = None
            elif shipment.tracking_unknown_since is None:
                shipment.tracking_unknown_since = now
            shipment.last_polled_at = now
            shipment.next_poll_at = poll_schedule.next_poll_at(
                now=now, unknown_since=shipment.tracking_unknown_since
            )
            update_fields = [
                "last_polled_at",
                "next_poll_at",
                "tracking_unknown_since",
            ]
            if latest_event_at and latest_event_at != shipment.last_event_at:
                shipment.last_event_at = latest_event_at
                update_fields.append("last_event_at")
                # Tracking is moving again — re-arm the staleness
                # alert so a future stall alerts admins afresh.
                if shipment.stale_alert_sent:
                    shipment.stale_alert_sent = False
                    update_fields.append("stale_alert_sent")
            if delivery_date and shipment.delivery_date != delivery_date:
                shipment.delivery_date = delivery_date
                update_fields.append("delivery_date")
            if str(summary.get("delivery_flag", "")) != shipment.delivery_flag:
                shipment.delivery_flag = str(summary.get("delivery_flag", ""))[
                    :4
                ]
                update_fields.append("delivery_flag")
            if str(summary.get("returned_flag", "")) != shipment.returned_flag:
                shipment.returned_flag = str(summary.get("returned_flag", ""))[
                    :4
                ]
                update_fields.append("returned_flag")
            raw_status = str(summary.get("shipment_status", ""))[:8]
            if raw_status != shipment.raw_shipment_status:
                shipment.raw_shipment_status = raw_status
                update_fields.append("raw_shipment_status")

            if new_state != old_state:
                shipment.shipment_state = new_state
                update_fields.append("shipment_state")

            shipment.save(update_fields=update_fields)

            if new_state != old_state:
                cls._apply_order_status_transition(shipment.order, new_state)
                cls._maybe_notify_arrival(shipment, new_state, old_state)

        return shipment

    # ------------------------------------------------------------------
    # Stations sync (Phase 2)
    # ------------------------------------------------------------------

    @classmethod
    def sync_stations(
        cls,
        *,
        country: str,
        kinds: tuple[int, ...] | None = None,
    ) -> dict[str, int]:
        """Refresh ``AcsStation`` from the ``Acs_Stations`` endpoint.

        Mirrors :meth:`shipping_boxnow.services.BoxNowService.sync_lockers`,
        including the safety guard: when the API returns zero rows for
        a kind we *do not* deactivate existing rows for that kind —
        a transient API failure must not blank the entire local cache.

        ``country`` is required — the caller (``sync_acs_stations``)
        iterates the countries that have an active ACS ``ShippingRate``,
        so there is no longer a single "the" ACS country to default to.
        ``kinds`` defaults to that country's locker kinds plus the
        physical SHOP kind (1) so we keep our generic-shop fallback
        rows up to date. Pass it explicitly to sync a specific kind set.
        """
        from shipping_acs import config as acs_config

        country = country.upper()
        if kinds is None:
            country_kinds = acs_config.shop_kinds_for_country(country)
            # Always include kind 1 (physical SHOP) so the fallback
            # tier stays fresh — admins can hide it from the picker
            # via ``shop_kinds_by_country`` without losing the data.
            kinds = tuple(sorted({1, *country_kinds}))

        # A large answer no shopper waits for: its own read timeout.
        client = AcsClient(timeout=settings.ACS_STATIONS_HTTP_TIMEOUT)
        seen_pks: set[int] = set()
        # Track which kinds returned data so deactivation only fires
        # against those kinds. Otherwise a kind whose API call returned
        # zero rows (transient failure) would have all its stations
        # deactivated because they're absent from ``seen_pks`` —
        # exactly the cache-wiping outcome the per-kind ``continue``
        # was meant to prevent.
        successful_kinds: set[int] = set()
        upserted = 0

        for kind in kinds:
            rows = client.stations(country=country, shop_kind=kind)
            if not rows:
                # Zero rows is only suspicious when it CONTRADICTS the
                # cache: active rows exist locally but the API says the
                # kind is empty (transient upstream failure — skip
                # deactivation so the cache survives). A kind that is
                # empty both upstream and locally is a documented,
                # steady state (e.g. GR kind=7 "Smartpoint without
                # locker" has 0 stations since at least 2026-07; CY
                # kind=7 is documented to return nothing) — INFO, not
                # a daily WARNING.
                cached_active = AcsStation.objects.filter(
                    country_code=country,
                    shop_kind=kind,
                    is_active=True,
                ).count()
                if cached_active:
                    logger.warning(
                        "Acs_Stations returned zero rows for country=%s "
                        "kind=%s but %s active cached station(s) exist "
                        "— treating as a transient API failure and "
                        "skipping deactivation to avoid wiping the "
                        "cache.",
                        country,
                        kind,
                        cached_active,
                    )
                else:
                    logger.info(
                        "Acs_Stations: country=%s kind=%s is empty "
                        "upstream and has no cached rows — nothing to "
                        "sync for this kind.",
                        country,
                        kind,
                    )
                continue

            successful_kinds.add(kind)
            for row in rows:
                external_id = (
                    row.get("ACS_SHOP_STATION_ID_EN")
                    or row.get("ACS_SHOP_STATION_ID")
                    or ""
                )
                if not external_id:
                    continue
                # The (external_id, branch_code) PAIR is the locker
                # identity: external_id is the AREA station code shared
                # by every locker in that area (live API 2026-07-25:
                # 1,485 GR lockers, 135 distinct station codes, 1,484
                # distinct pairs). Upserting on external_id alone
                # collapsed each area to a single arbitrary locker and
                # hid ~90% of Smartpoints from the checkout picker.
                station, _created = AcsStation.objects.update_or_create(
                    external_id=external_id,
                    branch_code=str(row.get("ACS_SHOP_BRANCH_ID", "")),
                    defaults={
                        "shop_kind": kind,
                        "name": (row.get("ACS_SHOP_STATION_DESCR") or "")[:255],
                        "address_line_1": (row.get("ACS_SHOP_ADDRESS") or "")[
                            :255
                        ],
                        "city": (row.get("ACS_SHOP_AREA_DESCR") or "")[:120],
                        "postal_code": (row.get("ACS_SHOP_ZIPCODE") or "")[:20],
                        "country_code": country,
                        "phone": (row.get("ACS_SHOP_PHONES") or "")[:120],
                        "working_hours": (
                            row.get("ACS_SHOP_WORKING_HOURS") or ""
                        ),
                        "lat": _to_decimal(row.get("ACS_SHOP_LAT")),
                        "lng": _to_decimal(row.get("ACS_SHOP_LONG")),
                        "is_active": True,
                        "last_synced_at": timezone.now(),
                    },
                )
                seen_pks.add(station.pk)
                upserted += 1
            logger.info(
                "Acs_Stations: country=%s kind=%s synced %s row(s).",
                country,
                kind,
                len(rows),
            )

        # Per-kind deactivation: only deactivate stations of kinds
        # that returned data. A kind that errored out keeps all its
        # rows active so a later successful sync can re-confirm them.
        deactivated = 0
        if seen_pks and successful_kinds:
            deactivated = (
                AcsStation.objects.filter(
                    country_code=country,
                    shop_kind__in=successful_kinds,
                )
                .exclude(pk__in=seen_pks)
                .update(is_active=False)
            )
            if deactivated:
                # ``update`` sends no ``post_save``: the cached station
                # list would keep serving the withdrawn stations, and the
                # shippable countries a locker-only country lost.
                mark_model_stale(AcsStation)

        return {"upserted": upserted, "deactivated": deactivated}

    # ------------------------------------------------------------------
    # Label / PDF helpers
    # ------------------------------------------------------------------

    @classmethod
    def fetch_label_bytes(cls, shipment: AcsShipment) -> bytes:
        """Return the PDF label bytes for ``shipment``, cached for 1h.

        The print layout (thermal vs. laser) comes from the ACS
        provider metadata via :func:`acs_config.print_type` so ops
        can switch without a redeploy. The cache key includes the
        print type so flipping the metadata invalidates only the
        layout that changed.
        """
        from shipping_acs import config as acs_config

        if not shipment.voucher_no:
            raise AcsAPIError(
                alias="ACS_Print_Voucher",
                error_message=(
                    "Cannot fetch a label before the voucher is created."
                ),
            )
        pt = acs_config.print_type()
        cache_key = f"acs:label:{shipment.voucher_no}:pt{pt}"
        cached = cache.get(cache_key)
        if cached:
            # Stamp on the cache-hit path too: the entry may predate the
            # column, and a warm cache must not leave a printed voucher
            # looking unprinted for the rest of the hour.
            cls._mark_label_printed(shipment)
            return cached

        pdf = AcsClient().print_voucher(shipment.voucher_no, print_type=pt)
        cache.set(cache_key, pdf, timeout=_LABEL_CACHE_TTL)
        cls._mark_label_printed(shipment)
        return pdf

    @staticmethod
    def _mark_label_printed(shipment: AcsShipment) -> None:
        """Record that ACS_Print_Voucher has run for this voucher.

        Every label download in the codebase funnels through
        ``fetch_label_bytes`` (admin action, order API, carrier
        adapter), so this is the one choke point where "the merchant
        printed it" is observable. Idempotent — the first print wins and
        later views are free.
        """
        if shipment.label_printed_at is not None:
            return
        shipment.label_printed_at = timezone.now()
        shipment.save(update_fields=["label_printed_at", "updated_at"])

    @classmethod
    def fetch_labels_pdf(
        cls, shipments: Iterable[AcsShipment]
    ) -> tuple[bytes, list[dict[str, Any]]]:
        """Merge the labels for ``shipments`` into one printable PDF.

        ACS has no bulk print — ``ACS_Print_Voucher`` takes a single
        ``Voucher_No``, and no other alias in the manual prints more
        than one — so this is N calls, each already cached for an hour
        by :meth:`fetch_label_bytes`, concatenated on our side. One file
        is one print job on the thermal roll, which is the point: ACS
        refuses the daily manifest while ANY voucher on it is unprinted,
        so "print everything outstanding" is the operation that actually
        unblocks a pickup list, and doing it one order at a time is how
        a voucher gets missed.

        A voucher that fails is collected and reported, never raised.
        One bad row must not stop the others from printing — that is the
        exact failure shape this whole path exists to avoid. Returns
        ``(pdf_bytes, failures)``; ``pdf_bytes`` is empty only when every
        voucher failed.
        """
        from pypdf import PdfReader, PdfWriter

        writer = PdfWriter()
        failures: list[dict[str, Any]] = []

        for shipment in shipments:
            if not shipment.voucher_no:
                failures.append(
                    {
                        "shipment_id": shipment.pk,
                        "order_id": shipment.order_id,
                        "voucher_no": "",
                        "error": "no voucher minted yet",
                    }
                )
                continue
            try:
                pdf = cls.fetch_label_bytes(shipment)
                for page in PdfReader(BytesIO(pdf)).pages:
                    writer.add_page(page)
            except Exception as exc:
                logger.exception(
                    "fetch_labels_pdf: voucher %s (order #%s) could not be "
                    "printed — continuing with the rest",
                    shipment.voucher_no,
                    shipment.order_id,
                )
                failures.append(
                    {
                        "shipment_id": shipment.pk,
                        "order_id": shipment.order_id,
                        "voucher_no": shipment.voucher_no,
                        "error": str(exc),
                    }
                )

        if not writer.pages:
            return b"", failures

        buffer = BytesIO()
        writer.write(buffer)
        logger.info(
            "fetch_labels_pdf: merged %s label page(s), %s failure(s)",
            len(writer.pages),
            len(failures),
        )
        return buffer.getvalue(), failures

    @classmethod
    def fetch_pickup_list_pdf(cls, pickup_list: AcsPickupList) -> bytes:
        """Return the manifest PDF for ``pickup_list``, cached for 1h."""
        cache_key = f"acs:pickup_list:{pickup_list.pickup_list_no}"
        cached = cache.get(cache_key)
        if cached:
            return cached
        pdf = AcsClient().print_pickup_list(
            mass_number=pickup_list.pickup_list_no,
            pickup_date=pickup_list.issued_at.date().isoformat(),
        )
        cache.set(cache_key, pdf, timeout=_LABEL_CACHE_TTL)
        return pdf

    @classmethod
    def fetch_pod(cls, shipment: AcsShipment) -> bytes:
        """Return the proof-of-delivery PDF for ``shipment``."""
        return AcsClient().pod_from_reference_no(str(shipment.order_id))

    # ------------------------------------------------------------------
    # COD payouts reconciliation (Phase 4c)
    # ------------------------------------------------------------------

    @classmethod
    def reconcile_cod_payouts(
        cls,
        *,
        cod_payment_date: date | None = None,
        user_locals: str = "GR",
        silent_for_customer: bool = False,
    ) -> dict[str, int]:
        """Mirror ACS_COD_Beneficiary_Info into AcsCodPayout rows.

        Idempotent: re-runs upsert by ``(voucher_no, cod_payment_date)``
        (by ``row_fingerprint`` for a row with no readable voucher).
        Each row is linked back to its ``AcsShipment`` when the
        matching voucher number is found locally — accounting can then
        join through to the originating ``Order`` for reconciliation.

        Per the ACS PDF ("ACS_COD_Beneficiary_Info" demo response) the
        payout row carries the voucher number in ``POD`` — there is NO
        ``Voucher_No`` column (the original implementation assumed one
        and silently skipped every real payout row for 10 weeks; prod,
        discovered 2026-07-11). ``Customer_RefNo_1`` /
        ``Customer_RefNo_2`` echo the ``Reference_Key1/2`` we send at
        voucher mint (``order.id`` / ``order.uuid``) and serve as
        fallback match keys when ``POD`` is EMPTY — never when it is
        readable but unknown, which is a parcel that is not ours. A payout
        that remits a different sum than the shipment's COD amount is left
        unattributed for staff, never settled at the shipment's amount.

        ``silent_for_customer=True`` suppresses the customer-facing
        COMPLETED email/toast for orders flipped by this run. Both
        callers pass it: the backfill command (weeks-old orders must
        not suddenly email customers) and the nightly beat task (the
        customer already got the DELIVERED notification and paid the
        courier in person — site-owner decision 2026-07-11 that the
        COD reconcile never emails customers). Internal state still
        flows: order_paid fires, history is logged, status advances.

        Returns a counters dict for the Celery task to log. ``upserted``
        counts rows with a voucher. ``skipped`` counts rows with no
        readable voucher and no reference match: they are stored too (no
        voucher, keyed on ``AcsCodPayout.row_fingerprint``) but not
        attributed, and together with ``unmatched`` rows they alert the
        store's operators because unmatched payout money must be
        investigated.
        """
        # Lazy import — keeps service-module import cheap when COD is
        # not used and avoids forcing the full Money/decimal stack on
        # callers that only need shipment-related helpers.
        from decimal import Decimal

        from django.core.exceptions import ValidationError
        from djmoney.money import Money

        from shipping_acs.models import AcsCodPayout

        client = AcsClient()
        rows = client.cod_beneficiary_info(
            cod_payment_date=(
                cod_payment_date.isoformat() if cod_payment_date else ""
            ),
            user_locals=user_locals,
        )

        upserted = 0
        linked = 0
        skipped = 0
        # Distinct from ``skipped``: the voucher was readable, we just do
        # not know it. Money we cannot attribute, not money we cannot see.
        unmatched = 0
        for row in rows:
            # ``POD`` carries the voucher number on the wire (ACS PDF,
            # ACS_COD_Beneficiary_Info Table_Data schema).
            voucher_no = str(row.get("POD") or "").strip()

            shipment = None
            if voucher_no:
                shipment = AcsShipment.objects.filter(
                    voucher_no=voucher_no
                ).first()
            else:
                # The reference keys are only a fallback for a row whose
                # voucher could not be read. A voucher that IS readable
                # but unknown is somebody else's parcel (one made by hand
                # in the ACS portal, say): letting its free-text
                # reference pick one of our orders would mark that order
                # paid for a payout that is not its own.
                ref1 = str(row.get("Customer_RefNo_1") or "").strip()
                if ref1.isdigit():
                    shipment = AcsShipment.objects.filter(
                        order_id=int(ref1)
                    ).first()
                if shipment is None:
                    ref2 = str(row.get("Customer_RefNo_2") or "").strip()
                    if ref2:
                        try:
                            shipment = AcsShipment.objects.filter(
                                order__uuid=ref2
                            ).first()
                        except ValidationError, ValueError:
                            shipment = None
            if shipment is not None and not _payout_matches_cod_amount(
                row, shipment
            ):
                # Remitted a different sum than the shipment collects:
                # settling at the shipment's amount would book money that
                # never arrived (or hide money that did). Left unattributed
                # so it lands in staff review with the other payouts no
                # shipment explains.
                logger.error(
                    "reconcile_cod_payouts: payout for voucher %r pays out "
                    "%r but shipment %s collects %s — not settling the "
                    "order, staff review",
                    voucher_no or shipment.voucher_no,
                    row.get("Parcel_COD_Amount"),
                    shipment.pk,
                    shipment.cod_amount,
                )
                shipment = None
            # When a shipment matched, its voucher number is canonical
            # for the payout row — covers both an empty POD (Greek PDF
            # demo shows one) and a POD value we failed to recognise.
            if shipment is not None and shipment.voucher_no:
                voucher_no = shipment.voucher_no

            payment_date = parse_datetime(row.get("COD_Payment_Date") or "")
            payment_date_only = (
                payment_date.date() if payment_date else cod_payment_date
            )

            if shipment is not None:
                linked += 1

            defaults = {
                "shipment": shipment,
                "customer_code": str(row.get("Customer_Code", "") or "")[:32],
                "pod": str(row.get("POD", "") or "")[:255],
                "parcel_sender": str(row.get("Parcel_Sender", "") or "")[:255],
                "parcel_receiver": str(row.get("Parcel_Receiver", "") or "")[
                    :255
                ],
                "parcel_pickup_date": _parse_dt(row.get("Parcel_Pickup_Date")),
                "parcel_delivery_date": _parse_dt(
                    row.get("Parcel_Delivery_Date")
                ),
                "customer_ref_no_1": str(row.get("Customer_RefNo_1", "") or "")[
                    :32
                ],
                "customer_ref_no_2": str(row.get("Customer_RefNo_2", "") or "")[
                    :64
                ],
                "cod_amount_total": Money(
                    Decimal(str(row.get("Parcel_COD_Amount", 0) or 0)),
                    "EUR",
                ),
                "cod_amount_cash": Money(
                    Decimal(str(row.get("COD_Amount_Cach", 0) or 0)),
                    "EUR",
                ),
                "cod_amount_card": Money(
                    Decimal(str(row.get("COD_Amount_CreditCard", 0) or 0)),
                    "EUR",
                ),
                "raw_payload": row,
            }

            if not voucher_no:
                # No voucher could be read (empty POD, neither
                # Customer_RefNo matched). The row is still real money,
                # so it is stored like any other, keyed on a fingerprint
                # of what identifies it: with no voucher there is no
                # other key, and an empty voucher_no would make every
                # such row of a date the same row.
                skipped += 1
                logger.warning(
                    "reconcile_cod_payouts: payout row has no readable "
                    "voucher — POD=%r Customer_RefNo_1=%r "
                    "Customer_RefNo_2=%r Parcel_COD_Amount=%r "
                    "Parcel_Delivery_Date=%r",
                    row.get("POD"),
                    row.get("Customer_RefNo_1"),
                    row.get("Customer_RefNo_2"),
                    row.get("Parcel_COD_Amount"),
                    row.get("Parcel_Delivery_Date"),
                )
                AcsCodPayout.objects.update_or_create(
                    row_fingerprint=_payout_row_fingerprint(
                        row, payment_date_only
                    ),
                    defaults={
                        **defaults,
                        "voucher_no": "",
                        "cod_payment_date": payment_date_only,
                    },
                )
                continue

            AcsCodPayout.objects.update_or_create(
                voucher_no=voucher_no,
                cod_payment_date=payment_date_only,
                defaults=defaults,
            )
            upserted += 1

            # COD payment confirmation. ACS only returns a payout row
            # once the courier has remitted the cash to us, so reaching
            # this branch means the customer DID pay on delivery —
            # safe to mark the order as paid. Idempotent: only flips
            # PENDING; re-runs of a payout that's already been
            # reconciled are no-ops.
            if shipment is not None:
                cls._mark_cod_order_paid_if_pending(
                    shipment, silent_for_customer=silent_for_customer
                )
            else:
                # ACS remitted money for a voucher that is not ours to
                # recognise. The row IS persisted (it is real money, and
                # the raw payload is the only record of it), but nothing
                # here can attribute it, so it needs a human.
                #
                # This used to be invisible: ``skipped`` counts only rows
                # whose voucher could not be READ at all, so a row with a
                # perfectly legible but unknown voucher was upserted,
                # counted as a success, and never alerted. Production
                # 2026-09-08 held two of them — 2417791935 (2026-06-11,
                # EUR 24.49) and 2431665832 (2026-08-20, EUR 24.97), both
                # on our own Customer_Code, both hand-made in the ACS
                # portal rather than minted by the shop — and 30 days of
                # logs contained not one unmatched-payout warning.
                unmatched += 1
                # The amounts as booked on the payout row (the raw ACS
                # strings stay in its raw_payload).
                logger.warning(
                    "reconcile_cod_payouts: payout matches no shipment — "
                    "voucher=%r customer_code=%r amount=%s cash=%s card=%s "
                    "delivered=%r picked_up=%r receiver=%r sender=%r "
                    "ref1=%r ref2=%r cod_payment_date=%r",
                    voucher_no,
                    row.get("Customer_Code"),
                    defaults["cod_amount_total"].amount,
                    defaults["cod_amount_cash"].amount,
                    defaults["cod_amount_card"].amount,
                    row.get("Parcel_Delivery_Date"),
                    row.get("Parcel_Pickup_Date"),
                    row.get("Parcel_Receiver"),
                    row.get("Parcel_Sender"),
                    row.get("Customer_RefNo_1"),
                    row.get("Customer_RefNo_2"),
                    payment_date_only,
                )

        if skipped or unmatched:
            cls._alert_admins_unmatched_payouts(
                skipped=skipped,
                unmatched=unmatched,
                cod_payment_date=cod_payment_date,
            )

        logger.info(
            "reconcile_cod_payouts: cod_payment_date=%s rows=%s upserted=%s "
            "linked=%s unmatched=%s unreadable=%s",
            cod_payment_date,
            len(rows),
            upserted,
            linked,
            unmatched,
            skipped,
        )

        return {
            "upserted": upserted,
            "linked": linked,
            "skipped": skipped,
            "unmatched": unmatched,
            "rows": len(rows),
        }

    @staticmethod
    def _alert_admins_unmatched_payouts(
        *,
        skipped: int,
        unmatched: int = 0,
        cod_payment_date: date | None,
    ) -> None:
        """Email the tenant's operators about unattributable payout rows.

        Either kind means ACS remitted COD money we can't tie to an
        order — silently dropping them is how the original Voucher_No
        mapping bug went unnoticed for 10 weeks. The two are reported
        separately because they need different follow-up:

        * ``unmatched`` — the voucher was legible, we just don't know
          it. In practice a voucher created by hand in the ACS portal
          rather than minted by the shop, so the money is real and the
          parcel simply never existed here. Reconcile it as an
          off-system sale.
        * ``skipped`` — no voucher could be read at all (empty ``POD``
          and neither ``Customer_RefNo`` matched). Nothing identifies
          the row; it needs the ACS beneficiary report to interpret.

        Both kinds are stored, so the email only points at the payout
        list's "matches no shipment" filter, which is what the
        dashboard's counter counts too.

        Best-effort: an SMTP failure must not fail the reconcile itself
        (the payout rows are already persisted).
        """
        from emails.send import send_email
        from shipping_acs.emails import UnattributablePayouts

        try:
            send_email(
                "ops.unattributable_cod_payouts",
                UnattributablePayouts(
                    unmatched=unmatched,
                    skipped=skipped,
                    cod_payment_date=cod_payment_date,
                ),
            )
        except Exception as exc:
            logger.error(
                "reconcile_cod_payouts: failed to send unmatched-payout "
                "admin alert: %s",
                exc,
            )

    @classmethod
    def record_cod_received_outside_acs(
        cls, shipment: AcsShipment, *, user, note: str
    ) -> AcsShipment:
        """Record that the merchant was paid this parcel's COD by another route.

        ACS's payout statement is the default evidence a COD parcel was
        remitted, and ``AcsCodPayout`` is never forged to say otherwise.
        When the money demonstrably arrived without ACS ever reporting it
        (production order 73: delivered 2026-05-23, no payout on any date
        ACS reports, merchant confirms receipt), this is the explicit,
        audited way to settle the parcel. It stamps who/when/why on the
        shipment, which the unremitted-COD watcher then skips, and marks
        the order paid through the same path the reconcile uses (a no-op
        when an operator already did).

        Refuses unless the parcel is a delivered COD shipment with an
        amount due, has no ACS payout row, and is not already recorded.
        Atomic under the shipment row lock, so a double submit settles
        once and the second call is refused.
        """
        from shipping_acs.enum.charge_type import AcsChargeType
        from shipping_acs.exceptions import AcsCodSettlementError
        from shipping_acs.models import AcsCodPayout

        note = (note or "").strip()
        if not note:
            raise AcsCodSettlementError(gettext("A note is required."))

        with transaction.atomic():
            locked = lock_with_order(AcsShipment.objects.filter(pk=shipment.pk))
            if (
                locked.charge_type != AcsChargeType.COD
                or locked.cod_amount.amount <= 0
            ):
                raise AcsCodSettlementError(
                    gettext(
                        "Only a cash-on-delivery shipment with an amount due "
                        "can be settled."
                    )
                )
            if locked.shipment_state != AcsShipmentState.DELIVERED:
                raise AcsCodSettlementError(
                    gettext(
                        "Only a delivered shipment can be settled "
                        "(this one is %(state)s)."
                    )
                    % {"state": locked.get_shipment_state_display()}
                )
            if locked.cod_received_outside_acs_at is not None:
                raise AcsCodSettlementError(
                    gettext(
                        "This shipment is already recorded as received "
                        "outside ACS."
                    )
                )
            if (
                locked.voucher_no
                and AcsCodPayout.objects.filter(
                    voucher_no=locked.voucher_no
                ).exists()
            ):
                raise AcsCodSettlementError(
                    gettext(
                        "ACS already reported a payout for this voucher; "
                        "there is nothing to settle."
                    )
                )

            locked.cod_received_outside_acs_at = timezone.now()
            locked.cod_received_outside_acs_by_id = staff_id(user)
            locked.cod_received_outside_acs_note = note
            locked._change_reason = "COD received outside ACS"
            locked.save(
                update_fields=[
                    "cod_received_outside_acs_at",
                    "cod_received_outside_acs_by_id",
                    "cod_received_outside_acs_note",
                ]
            )
            cls._mark_cod_order_paid_if_pending(
                locked, silent_for_customer=True
            )

        logger.info(
            "ACS COD received outside ACS: order=%s voucher=%s amount=%s "
            "recorded_by=%s",
            locked.order_id,
            locked.voucher_no,
            locked.cod_amount,
            user.pk,
        )
        return locked

    @staticmethod
    def reconcile_cod_payout(payout: AcsCodPayout, *, user, note: str):
        """Record that staff accounted for a payout no shipment explains.

        Money ACS paid for a voucher the store never minted (or with no
        readable voucher at all) can never be linked to an order, so
        nothing but a person can close it. This stamps who, when and why;
        the dashboard counter (``attention.unattributed_payouts``) then
        stops counting the row. The row itself is never edited or deleted.

        Refuses a blank note, a payout already tied to a shipment (it is
        attributed, nothing to reconcile) and one already reconciled.
        Atomic under the row lock, so a double submit reconciles once.
        """
        from shipping_acs.exceptions import AcsPayoutReconciliationError
        from shipping_acs.models import AcsCodPayout

        note = (note or "").strip()
        if not note:
            raise AcsPayoutReconciliationError(gettext("A note is required."))

        with transaction.atomic():
            locked = AcsCodPayout.objects.select_for_update().get(pk=payout.pk)
            if locked.shipment_id is not None:
                raise AcsPayoutReconciliationError(
                    gettext(
                        "This payout is tied to a shipment; there is "
                        "nothing to reconcile."
                    )
                )
            if locked.reconciled_at is not None:
                raise AcsPayoutReconciliationError(
                    gettext("This payout is already reconciled.")
                )
            locked.reconciled_at = timezone.now()
            locked.reconciled_by_id = staff_id(user)
            locked.reconciliation_note = note
            locked.save(
                update_fields=[
                    "reconciled_at",
                    "reconciled_by_id",
                    "reconciliation_note",
                    "updated_at",
                ]
            )

        logger.info(
            "ACS COD payout reconciled: payout=%s voucher=%r amount=%s "
            "reconciled_by=%s",
            locked.pk,
            locked.voucher_no,
            locked.cod_amount_total,
            user.pk,
        )
        return locked

    @classmethod
    def _mark_cod_order_paid_if_pending(
        cls, shipment: AcsShipment, *, silent_for_customer: bool = False
    ) -> None:
        """Flip the linked order from PENDING payment to COMPLETED.

        Mirrors what ``Order.mark_as_paid`` does for online payments,
        but adapted for the COD path where the customer pays the
        courier in cash on delivery and ACS later remits the amount.
        Fires ``order_paid`` so the standard signal chain (Meta CAPI
        Purchase dispatch) runs — ``mark_as_paid`` only persists
        ``payment_status``; the post_save handler in
        ``src/order/signals/handlers.py`` only emits ``order_paid`` on a
        PENDING → PROCESSING status transition with ``is_paid=True``,
        and COD orders are already at PROCESSING by the time we reach
        here (status was advanced at voucher-mint time). After the
        flip, attempts the DELIVERED → COMPLETED auto-advance so
        accounting matches the lifecycle.
        """
        from order.lifecycle.service import OrderLifecycleService
        from order.payments.offline_settlement import (
            OfflineSettlementService,
        )
        from order.signals import order_paid

        order = getattr(shipment, "order", None)
        if order is None:
            return
        # The status flip and the ledger row are one atomic step under the
        # order lock (``settle_cod_payment``); what follows is only run by
        # the call that settled it.
        if not OfflineSettlementService.settle_cod_payment(
            order,
            amount=shipment.cod_amount,
            provider=_COD_PAYMENT_METHOD,
            reference=shipment.voucher_no,
        ):
            return
        logger.info(
            "ACS COD reconcile: order=%s payment_status PENDING -> "
            "COMPLETED (voucher=%s)",
            order.id,
            shipment.voucher_no,
        )
        # Idempotent on the dispatch side: every Purchase reuses the
        # event_id stored on order.metadata at checkout submit, the
        # MetaCapiEventLog row is unique on event_id, and _dispatch
        # short-circuits when an existing row is already SENT. So a
        # double-fire (e.g. a payout being upserted twice) results in
        # one Meta event, not two.
        order_paid.send(sender=type(order), order=order)
        OrderLifecycleService.maybe_advance_to_completed(
            order, silent_for_customer=silent_for_customer
        )

    # ------------------------------------------------------------------
    # Private helpers — order status
    # ------------------------------------------------------------------

    @staticmethod
    def order_status_for_shipment_state(
        mapped_state: AcsShipmentState, current_status: str
    ) -> str | None:
        """The order status a shipment state implies, or ``None``.

        ``None`` means "leave the order alone": it is already in a
        terminal status, already where this state would put it, or the
        state carries no order-level meaning (``new``, an in-transit
        state for an order that is already past SHIPPED, and a
        ``canceled`` shipment for an order that already shipped: a
        voucher retired after the parcel left is a fact about the
        voucher, and a shipped order can no longer be canceled).

        Public and side-effect free because two callers need the same
        answer — the live poll, which then performs the transition, and
        ``manage.py reconcile_acs_order_status``, which needs to report
        the drift it is about to repair without writing anything. Having
        the replay re-derive "returned means RETURNED" for itself is
        exactly how the two would drift apart.
        """
        if current_status in TERMINAL_ORDER_STATUSES:
            return None

        new_status: str | None = None
        if mapped_state in _SHIPPED_STATES:
            if current_status in _PRE_SHIPPED_ORDER_STATUSES:
                new_status = "SHIPPED"
        elif mapped_state == AcsShipmentState.DELIVERED:
            new_status = "DELIVERED"
        elif mapped_state in (
            AcsShipmentState.RETURNED,
            AcsShipmentState.LOST,
        ):
            new_status = "RETURNED"
        elif (
            mapped_state == AcsShipmentState.CANCELED
            and current_status in _PRE_SHIPPED_ORDER_STATUSES
        ):
            new_status = "CANCELED"

        if new_status == current_status:
            return None
        return new_status

    @classmethod
    def voucher_retired_on_shipped_order(
        cls, mapped_state: AcsShipmentState, current_status: str
    ) -> bool:
        """Whether a canceled shipment sits on an order that already shipped.

        :meth:`order_status_for_shipment_state` leaves that order alone, so
        the pair is not drift to repair. It is still worth a person's
        attention (a voucher retired while the parcel was in transit), and
        ``manage.py reconcile_acs_order_status`` reports it. Answered from
        the mapping, so the rule has one home.
        """
        return (
            mapped_state == AcsShipmentState.CANCELED
            and current_status not in TERMINAL_ORDER_STATUSES
            and cls.order_status_for_shipment_state(
                mapped_state, current_status
            )
            is None
        )

    @classmethod
    def _apply_order_status_transition(
        cls,
        order: Order,
        mapped_state: AcsShipmentState,
        *,
        silent_for_customer: bool = False,
    ) -> None:
        """Advance the Order's status based on the ACS shipment state.

        Mirrors ``BoxNowService._apply_order_status_transition`` —
        same rules, different vocabulary.

        ``silent_for_customer`` exists for REPLAYS, where the carrier
        event is historic and the customer has long since moved on:
        emailing "your order was returned" about a July parcel in
        September is worse than saying nothing. The live poll leaves it
        ``False`` and behaves exactly as before.
        """
        from order.exceptions import InvalidStatusTransitionError
        from order.lifecycle.service import OrderLifecycleService

        current_status: str = order.status
        new_status = cls.order_status_for_shipment_state(
            mapped_state, current_status
        )
        if new_status is None:
            return

        if new_status == "CANCELED":
            # Never produced by ACS tracking: the admin retire action or
            # a voucher cancel, i.e. a parcel that never left (the
            # mapping returns it only for an order not yet shipped).
            OrderLifecycleService.cancel_for_dead_shipment(
                order, carrier="ACS", silent_for_customer=silent_for_customer
            )
            return

        # ACS occasionally jumps a parcel straight to DELIVERED between
        # two of our 15-min polls without us ever observing an
        # intermediate IN_TRANSIT/OUT_FOR_DELIVERY state — fast COD
        # routes especially go pickup_list → delivered same-day.
        # The order state machine only allows PROCESSING → SHIPPED →
        # DELIVERED, so a direct PROCESSING → DELIVERED jump is
        # rejected and the order stays stale at PROCESSING (verified
        # against prod order 73 on 2026-05-23: shipment_state=delivered
        # but order.status=PROCESSING two days later). Walk the
        # missing SHIPPED step first.
        #
        # RETURNED has the same gap (prod orders 179 & 189, 2026-07-20
        # and 2026-07-24: returned_flag=1 arrived while the order still
        # sat at PROCESSING, PROCESSING → RETURNED was rejected every
        # poll, and the return was never recorded). A returned parcel
        # was necessarily picked up and transported first — the ACS
        # tracking summary marks shipment_status 7 with returned_flag=1
        # AND delivery_flag=1 (the delivery back to the sender) — so
        # bridging through SHIPPED is truthful. The SHIPPED hop is
        # silent on this path: "your order is on the way" moments
        # before "your order was returned" would mislead; the RETURNED
        # transition sends its own status-update email.
        if (
            new_status in ("DELIVERED", "RETURNED")
            and current_status in _PRE_SHIPPED_ORDER_STATUSES
        ):
            try:
                OrderLifecycleService.update_order_status(
                    order,
                    "SHIPPED",
                    silent_for_customer=(
                        silent_for_customer or new_status == "RETURNED"
                    ),
                )
            except InvalidStatusTransitionError as exc:
                logger.warning(
                    "ACS poll: cannot bridge order=%s through SHIPPED "
                    "before %s (%r → SHIPPED): %s",
                    order.id,
                    new_status,
                    current_status,
                    exc,
                )
                return
            logger.info(
                "ACS poll: bridged order=%s through SHIPPED "
                "(%r → SHIPPED → %r; shipment jumped to %r without an "
                "observed in-transit state)",
                order.id,
                current_status,
                new_status,
                str(mapped_state),
            )

        try:
            OrderLifecycleService.update_order_status(
                order, new_status, silent_for_customer=silent_for_customer
            )
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "ACS poll: invalid order-status transition for order=%s "
                "(%r → %r): %s",
                order.id,
                current_status,
                new_status,
                exc,
            )
            return

        # When the carrier marks DELIVERED for an already-paid online
        # order, COMPLETED is reachable in the same pass. COD orders
        # stay at DELIVERED here and only advance once the daily
        # reconcile flips payment_status (handled by
        # AcsService._mark_cod_order_paid_if_pending).
        #
        # ``silent_for_customer=True`` because the customer just got
        # the DELIVERED email + toast in this same transition; a
        # COMPLETED notification ~ms later would read as a duplicate.
        # COMPLETED still fires the signal + history row + state
        # advance — only the user-visible email/WS dispatches are
        # skipped.
        if new_status == "DELIVERED":
            OrderLifecycleService.maybe_advance_to_completed(
                order, silent_for_customer=True
            )

    @classmethod
    def _advance_pending_order_to_processing(cls, order: Order) -> None:
        """Bump a PENDING order to PROCESSING after voucher mint.

        For COD / offline-paid orders the order sits at PENDING through
        the entire create_order_from_cart flow because nothing
        else advances payment_status either; without this nudge the
        shopper sees "Εκκρεμεί" forever even after the voucher is live
        at ACS and the courier has been engaged. Online-paid orders
        already reach PROCESSING via PaymentSettlementService.handle_payment_
        succeeded — the guard below makes that path a no-op rather
        than tripping the state-machine validator.

        Status is read with a fresh single-column query rather than
        ``order.refresh_from_db(fields=["status"])``; the latter leaves
        other fields deferred, and ``Order.__init__`` lazy-loads them
        when it snapshots ``_original_tracking_number`` etc., which
        recurses through the manager.
        """
        from order.exceptions import InvalidStatusTransitionError
        from order.lifecycle.service import OrderLifecycleService
        from order.models.order import Order as _Order

        current_status = (
            _Order.objects.filter(pk=order.pk)
            .values_list("status", flat=True)
            .first()
        )
        if current_status != "PENDING":
            return
        order.status = current_status
        try:
            OrderLifecycleService.update_order_status(order, "PROCESSING")
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "ACS voucher mint: could not advance order=%s PENDING -> "
                "PROCESSING: %s",
                order.id,
                exc,
            )

    @classmethod
    def _maybe_notify_arrival(
        cls,
        shipment: AcsShipment,
        new_state: AcsShipmentState,
        old_state: AcsShipmentState,
    ) -> None:
        """Tell the customer once, on the first OUT_FOR_DELIVERY.

        Firing on the edge alone sent it again every time the parcel
        re-entered the state. ACS's ``shipment_status`` is a snapshot of
        the parcel's current leg, not a monotonic sequence, and only
        terminal states are protected from moving backwards — so a
        parcel loaded on a vehicle (4), returned to the depot at end of
        shift (3) and loaded again next morning (4) walked
        OUT_FOR_DELIVERY → AT_DESTINATION → OUT_FOR_DELIVERY and
        notified twice. Reproduced with exactly that sequence.

        The publish, then the mark, in one `on_commit` hook:
        `dispatch_on_commit` runs the mark as its `then`, once the publish
        has been HANDED OVER. A rolled-back poll neither sends nor marks.
        When the broker is unreachable the publish is kept as a
        `DeferredDispatch` that `redispatch_deferred_tasks` publishes
        again, so the notification is owed and will be sent, and the mark
        stops the next poll from queueing a second one. If the row cannot
        be written either there is no mark: the payload is in the log line
        and the parcel's next return to OUT_FOR_DELIVERY notifies. Marking
        BEFORE the publish would be the permanent silent miss, because the
        mark would outlive a message that never left. The remaining window
        is a process killed between the publish and the mark, which risks
        at most ONE duplicate (publish landed, mark did not), and
        `acs_send_arrival_notification` says outright that "both calls
        are idempotent enough for duplicate delivery to be acceptable".
        The bug being fixed here was SYSTEMATIC duplication on every
        depot cycle, which is a different thing from tolerating one.

        The `arrival_notified_at__isnull=True` predicate on the update
        keeps the mark idempotent.
        """
        if (
            new_state != AcsShipmentState.OUT_FOR_DELIVERY
            or old_state == AcsShipmentState.OUT_FOR_DELIVERY
            or shipment.arrival_notified_at is not None
        ):
            return

        from shipping_acs.tasks import acs_send_arrival_notification

        shipment_pk = shipment.pk

        def _mark_notified() -> None:
            AcsShipment.objects.filter(
                pk=shipment_pk, arrival_notified_at__isnull=True
            ).update(arrival_notified_at=timezone.now())

        # `dispatch_on_commit` pins the schema HERE, at registration: this
        # runs under the per-tenant poll fanout, and an `on_commit` hook
        # fires after the request's schema context can unwind.
        dispatch_on_commit(
            acs_send_arrival_notification, [shipment_pk], then=_mark_notified
        )


# The ACS_COD_Beneficiary_Info columns that tell one payout row from
# another. Hashed (with the payment date) into the idempotency key of a row
# that carries no voucher, so they are fields ACS fixes once the parcel is
# paid; the full row stays in ``raw_payload``.
_PAYOUT_IDENTITY_COLUMNS = (
    "Customer_Code",
    "POD",
    "Customer_RefNo_1",
    "Customer_RefNo_2",
    "Parcel_Sender",
    "Parcel_Receiver",
    "Parcel_Pickup_Date",
    "Parcel_Delivery_Date",
    "Parcel_COD_Amount",
    "COD_Amount_Cach",
    "COD_Amount_CreditCard",
    "COD_Payment_Date",
)


#: What a courier payout may differ from the shipment's COD amount by.
_PAYOUT_AMOUNT_TOLERANCE = Decimal("0.01")


def _payout_matches_cod_amount(row: dict, shipment: AcsShipment) -> bool:
    """Whether the payout row pays out the COD amount the shipment collects.
    An unreadable amount does not match."""
    try:
        paid_out = Decimal(str(row.get("Parcel_COD_Amount")))
    except InvalidOperation:
        return False
    return (
        abs(paid_out - shipment.cod_amount.amount) <= _PAYOUT_AMOUNT_TOLERANCE
    )


def _payout_row_fingerprint(
    row: dict[str, Any], payment_date: date | None
) -> str:
    """Stable SHA-256 of the fields that identify a payout row.

    The upsert key of ``AcsCodPayout`` rows with no voucher: the same ACS
    row fetched again hashes the same, two different rows of one payment
    date hash differently.
    """
    canonical = json.dumps(
        [
            str(row.get(column) or "").strip()
            for column in _PAYOUT_IDENTITY_COLUMNS
        ]
        + [payment_date.isoformat() if payment_date else ""],
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _to_decimal(value: Any) -> Decimal | None:
    """Coerce an ACS lat/lng value to Decimal, or None for blanks."""
    if value in (None, "", 0):
        return None
    try:
        return Decimal(str(value))
    except TypeError, ValueError, ArithmeticError:
        return None


def _parse_dt(value: Any) -> datetime | None:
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
