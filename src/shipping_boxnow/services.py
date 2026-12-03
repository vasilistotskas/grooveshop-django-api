from __future__ import annotations

import io
import logging
import time
import zipfile
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.cache.invalidation import mark_model_stale
from core.db.locks import LockWaitRanOut
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
)
from shipping.locks import lock_with_order
from shipping.services import DELIVERY_NOTES_MAX_LEN
from shipping_boxnow.client import BoxNowClient
from shipping_boxnow.enum import BoxNowParcelState, BoxNowPaymentMode
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowAuthError,
    BoxNowBusyError,
    BoxNowCancelRefusedError,
    BoxNowConfigError,
    BoxNowError,
    BoxNowRetryableError,
)
from shipping_boxnow.locks import writing_lockers
from shipping_boxnow.models import (
    BoxNowLocker,
    BoxNowParcelEvent,
    BoxNowShipment,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from order.models.order import Order

logger = logging.getLogger(__name__)

#: ``Order.payment_method`` of an order BoxNow collected cash for, and the
#: provider of its payment-ledger row.
_COD_PAYMENT_METHOD = "boxnow_cod"

# ---------------------------------------------------------------------------
# State-transition tables
# ---------------------------------------------------------------------------
# Using string literals to avoid importing order.enum.status at module level
# (would risk a circular import since order.checkout.service lazy-imports shipping_boxnow).

# BoxNow webhook events that should advance the Order to SHIPPED.
# Only applied when the order has not yet reached SHIPPED / a later state.
_SHIPPED_EVENTS: frozenset[str] = frozenset(
    {
        BoxNowParcelState.FINAL_DESTINATION,
        BoxNowParcelState.ACCEPTED_TO_LOCKER,
    }
)

# Order statuses that are "earlier" than SHIPPED — the only ones from which
# we are allowed to advance forward to SHIPPED.
_PRE_SHIPPED_STATUSES: frozenset[str] = frozenset({"PENDING", "PROCESSING"})

#: The status of a canceled order: its shipment gets no parcel.
_CANCELED_ORDER_STATUS = "CANCELED"

# Terminal Order statuses — never move backwards from these.
_TERMINAL_ORDER_STATUSES: frozenset[str] = frozenset(
    {"DELIVERED", "COMPLETED", "CANCELED", "RETURNED", "REFUNDED"}
)

# Label cache TTL in seconds (1 hour).
_LABEL_CACHE_TTL = 3600

#: BoxNow's answer to a creation under an ``orderNumber`` it already holds:
#: "Order number conflict. You are trying to create a delivery request for
#: order ID that has already been created." (API Manual v7.2, §5, p. 21;
#: partner-api-1.68.yaml, the 400 codes).
_ORDER_NUMBER_CONFLICT = "P410"


def _order_number(order_id: int) -> str:
    """The ``orderNumber`` BoxNow knows this order by.

    One definition for the creation payload and the lookup by
    ``orderNumber`` (``GET /api/v1/parcels?orderNumber=``, API Manual v7.2,
    §6.5.3), so the two can never ask about different numbers.
    """
    return str(order_id)


def _creation_attempted(metadata: dict) -> bool:
    """Whether a creation of this shipment's parcel may have reached BoxNow.

    Phase 1 of ``create_shipment_for_order`` stamps
    ``metadata['mint_started_at']`` before the request is sent, and the key
    stays (set to None) whatever the request did next; a refused or failed
    request also leaves ``metadata['last_error']``. A shipment with neither
    was never sent: the order was not paid, the store had no credentials,
    or the creation task never ran.
    """
    return "mint_started_at" in metadata or bool(metadata.get("last_error"))


def _last_error(exc: BoxNowAPIError) -> dict[str, Any]:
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


def _audit_envelope(payload: dict[str, Any]) -> dict[str, Any]:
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


def _delivery_terms(delivery_request: Any) -> dict[str, Any]:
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


class _ListedParcel(NamedTuple):
    """A parcel BoxNow lists under an order's ``orderNumber``.

    Only what a decision needs: the row also carries the recipient's
    contact details, which are never kept, logged or stored.
    """

    parcel_id: str
    state: BoxNowParcelState
    cancelation_requested: bool
    terms: dict[str, Any]


# BoxNow's voucher template prints ``items[].weight`` directly with a
# ``kg`` label and 2-decimal formatting — empirically verified by
# inspecting a stage voucher: sending ``189`` printed ``189.00 kg`` (NOT
# 0.189 kg). So the field is **kilograms**, not grams. The P421 cap
# (0..10^6) therefore caps kilograms — generous, but BoxNow's max
# physical compartment is ~30 kg so any sane parcel passes through
# the bound easily.
_BOXNOW_MAX_WEIGHT_KG = 1_000_000.0


def _format_parcel_weight_kg(weight_grams: int | None) -> float:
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


def _coordinate(raw: Any) -> Decimal | None:
    """A latitude/longitude we can actually store, or None.

    Bounds are geographic, not column capacity: a latitude of 500 is
    nonsense whatever the column allows, and checking the real range
    also keeps the value inside ``Decimal(max_digits=10,
    decimal_places=7)``.
    """
    try:
        value = Decimal(str(raw))
    except InvalidOperation, TypeError, ValueError:
        return None
    if not value.is_finite():
        return None
    return value


def _has_usable_coordinates(dest: dict) -> bool:
    lat = _coordinate(dest.get("lat"))
    lng = _coordinate(dest.get("lng"))
    if lat is None or lng is None:
        return False
    return abs(lat) <= 90 and abs(lng) <= 180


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
    from tenant.credentials import box_now_credentials

    creds = box_now_credentials()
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


class BoxNowService:
    """
    Application-level orchestration for BoxNow parcel deliveries.

    All public methods are classmethods so callers never need to
    instantiate the service; the service itself instantiates
    ``BoxNowClient`` on demand.

    Concurrency model
    -----------------
    Any method that modifies shared rows (``BoxNowShipment``,
    ``BoxNowParcelEvent``, ``Order``) uses ``select_for_update()``
    before entering the state-change block.  This prevents races
    between simultaneous Celery task runs and incoming webhook
    deliveries.
    """

    # ------------------------------------------------------------------
    # create_shipment_for_order
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 3-phase mint design constants — mirrors AcsService
    # ------------------------------------------------------------------

    # How long another Celery worker waits before re-attempting a mint
    # that another instance has already started. Larger than the BoxNow
    # HTTP timeout + retry budget so a healthy mint always wins; shorter
    # than the Celery soft-timeout so a crashed worker never permanently
    # strands a shipment. Mirrors AcsService — see the rationale there
    # for the 300s sizing (stage order 682, 2026-04-29).
    _MINT_CLAIM_TTL_SECONDS = 300

    @classmethod
    def create_shipment_for_order(cls, order: Order) -> BoxNowShipment:
        """
        Call BoxNow's delivery-request API and persist the IDs on the
        shipment row.

        Three-phase design — mirrors :meth:`AcsService.create_voucher_for_order`
        — that survives a connection-level failure between the API
        success and the local save:

        1. **Claim** — short atomic block: lock the shipment row,
           short-circuit on an existing parcel (``has_parcel``), and stamp
           ``metadata['mint_started_at']``. The claim prevents two
           concurrent Celery workers from both POSTing to BoxNow and
           minting duplicate parcels.
        2. **API call** — no DB lock, no open transaction. Network
           latency or ``idle_in_transaction_session_timeout`` can no
           longer roll back the local save after BoxNow already minted
           the parcel — the orphan-parcel risk goes away.
        3. **Persist** — fresh atomic + ``select_for_update`` race
           check. If another worker has already saved a delivery_request_id
           (the claim TTL expired during a slow API), our request becomes
           the duplicate and is recorded for manual reconciliation
           (BoxNow has no programmatic "delete delivery request" before
           it's finalised; ``cancel_shipment`` is the cleanup path).

        Idempotency: a shipment that already has a ``delivery_request_id``
        or a ``parcel_id`` is returned unchanged. A P410 (duplicate order
        number) means BoxNow already holds a delivery request under this
        ``orderNumber``, most often our own earlier request whose answer
        was lost: :meth:`_take_over_existing_parcel` looks it up and saves
        its parcel, or refuses as before (#606).
        """
        # A canceled order gets no parcel: finish its cancel instead.
        if (finished := cls._cancel_for_a_canceled_order(order)) is not None:
            return finished

        # ---- Phase 1: claim ----------------------------------------------
        with transaction.atomic():
            try:
                shipment: BoxNowShipment = lock_with_order(
                    BoxNowShipment.objects.filter(order_id=order.pk)
                )
            except BoxNowShipment.DoesNotExist as exc:
                raise ValueError(
                    f"Order {order.id} has no BoxNow shipment row. "
                    "Create a BoxNowShipment at order-creation time."
                ) from exc

            if shipment.has_parcel:
                logger.info(
                    "create_shipment_for_order: order=%s already has "
                    "parcel_id=%s delivery_request_id=%s — returning "
                    "existing shipment",
                    order.id,
                    shipment.parcel_id,
                    shipment.delivery_request_id,
                )
                return shipment

            # Never create a parcel for an order the shopper still owes
            # online: a prepaid parcel collects nothing at the locker.
            # ``shipment.order`` was loaded under this lock, so a payment
            # that landed a moment ago is seen.
            if shipment.order.awaits_online_payment:
                raise ShipmentAwaitingPaymentError(order.id)
            # Nor for an order that ships nothing but is not canceled
            # (``_cancel_for_a_canceled_order`` finishes that one): its
            # payment all went back, which leaves the order PROCESSING.
            if shipment.order.ships_nothing:
                raise ShipmentNotNeededError(order.id)

            # Before the claim is stamped, so a store that fills the
            # field in can dispatch again at once instead of waiting
            # out a claim nobody holds.
            if missing := missing_credentials():
                raise BoxNowConfigError(
                    "Missing required Tenant BoxNow fields: "
                    + ", ".join(missing)
                )

            metadata = shipment.metadata or {}
            age = cls._claim_age(metadata)
            if age is not None:
                if age < cls._MINT_CLAIM_TTL_SECONDS:
                    # Another worker is mid-flight. Surface as retryable
                    # so Celery backs off and re-checks. ``status_code=
                    # 409`` matches the semantic ("conflict — work already
                    # in progress"); nothing inspects it for routing.
                    raise BoxNowBusyError(
                        409,
                        message=(
                            f"BoxNow mint already in flight for order "
                            f"{order.id} (started {age:.1f}s ago) — "
                            "deferring to that worker."
                        ),
                    )
                # TTL expired but no parcel was saved. A prior worker
                # likely crashed AFTER BoxNow created the parcel but
                # BEFORE Phase 3 saved. BoxNow then answers this mint
                # with P410 and the parcel is taken over
                # (``_take_over_existing_parcel``).
                logger.warning(
                    "create_shipment_for_order: stale mint_started_at "
                    "for order=%s (age=%.1fs > TTL=%ds) without a "
                    "parcel — re-minting; a parcel the earlier attempt "
                    "created answers P410 and is taken over.",
                    order.id,
                    age,
                    cls._MINT_CLAIM_TTL_SECONDS,
                    extra={
                        "order_id": order.id,
                        "shipment_pk": shipment.pk,
                        "carrier": "boxnow",
                        "phase": "phase1_stale_claim",
                        "claim_age_seconds": age,
                    },
                )

            claimed = {
                **metadata,
                "mint_started_at": timezone.now().isoformat(),
            }
            last_error = metadata.get("last_error")
            if isinstance(last_error, dict) and "staff_alerted" in last_error:
                # A new attempt: if it fails too, staff hear about that
                # failure, from the task or the sweep.
                claimed["last_error"] = {
                    key: value
                    for key, value in last_error.items()
                    if key != "staff_alerted"
                }
            shipment.metadata = claimed
            update_fields = ["metadata", "updated_at"]

            # COD collects the customer's ACTUAL payable at the locker,
            # which is ``amount_due`` (order total minus any redeemed
            # loyalty discount) — NOT ``total_price`` (pre-discount).
            # Using total_price overcharged every discounted COD order by
            # the discount and disagreed with ``invoiceValue`` below
            # (also amount_due). Mirrors the ACS COD sync
            # (src/shipping_acs/services.py) including the ``> 0`` guard that
            # keeps the amount inside BoxNow's valid (0, 5000) range.
            # Filled here (not at row creation) because amount_due is
            # only persisted after the create_shipment_row hook fires.
            # Idempotent: re-runs see the existing non-zero amount and
            # skip the recompute.
            amount_due = getattr(order, "amount_due", None)
            if (
                shipment.payment_mode == BoxNowPaymentMode.COD
                and shipment.amount_to_be_collected.amount == 0
                and amount_due
                and amount_due.amount > 0
            ):
                shipment.amount_to_be_collected = amount_due
                update_fields.extend(
                    [
                        "amount_to_be_collected",
                        "amount_to_be_collected_currency",
                    ]
                )

            shipment.save(update_fields=update_fields)

        # ---- Phase 2: API call (no transaction, no lock) -----------------
        from tenant.credentials import (
            box_now_credentials,
            tenant_site_name,
        )

        bn_creds = box_now_credentials()
        notify_phone = bn_creds["notify_phone"]
        site_name = tenant_site_name() or "GrooveShop"
        warehouse_id = str(bn_creds["warehouse_id"])
        amount_due = getattr(order, "amount_due", None)
        invoice_value = str(amount_due.amount) if amount_due else "0.00"
        # ``notifyOnAccepted`` is the PARTNER (operations) email per
        # BoxNow API §3.4 — BoxNow sends us the success-notification +
        # PDF label here. The customer gets BoxNow's own customer-facing
        # notifications via ``destination.contactEmail`` / ``contactNumber``.
        from emails.sender import from_address
        from tenant.credentials import tenant_contact_email

        partner_notify_email = tenant_contact_email() or from_address()

        # BoxNow P408 rejects ``amountToBeCollected`` outside (0, 5000).
        # For PREPAID parcels the courier shouldn't collect anything;
        # force ``"0.00"`` so a prepaid cart over €5000 still mints.
        # COD parcels carry the real amount and are pre-validated at
        # row creation time (carrier.create_shipment_row).
        if shipment.payment_mode == BoxNowPaymentMode.PREPAID:
            amount_to_collect_str = "0.00"
        else:
            amount_to_collect_str = str(shipment.amount_to_be_collected.amount)

        # Anchor log for the COD-vs-PREPAID decision so a future
        # "why did the locker collect €0 / the wrong amount?" question
        # can be answered from logs alone. ``payment_mode`` is the
        # canonical discriminator; ``amount_to_be_collected`` is what
        # the courier will actually charge at the locker.
        logger.info(
            "BoxNow deliveryRequest amount: order=%s payment_mode=%s "
            "amount_to_collect=%s",
            order.id,
            shipment.payment_mode,
            amount_to_collect_str,
            extra={
                "order_id": order.id,
                "carrier": "boxnow",
                "payment_mode": shipment.payment_mode,
                "amount_to_collect": amount_to_collect_str,
                "pay_way_code": getattr(
                    getattr(order, "pay_way", None),
                    "provider_code",
                    None,
                ),
            },
        )

        # BoxNow's ``description`` field carries free-text per-delivery
        # context (per API Manual §6.3.1 example). For us that's the
        # customer's checkout note ("ring twice", "leave with porter")
        # — captured on ``Order.customer_notes`` and previously dropped
        # on the floor between Django and the carrier (reported by the
        # site owner 2026-05-16). Shared helper trims + caps to keep
        # the partner-portal box readable.
        from shipping.services import sanitize_delivery_notes

        payload: dict[str, Any] = {
            "orderNumber": _order_number(order.id),
            "description": sanitize_delivery_notes(order.customer_notes),
            "invoiceValue": invoice_value,
            "paymentMode": shipment.payment_mode,
            "amountToBeCollected": amount_to_collect_str,
            "notifyOnAccepted": partner_notify_email,
            "origin": {
                **({"contactNumber": notify_phone} if notify_phone else {}),
                "contactEmail": partner_notify_email,
                "contactName": site_name,
                "locationId": warehouse_id,
            },
            "destination": {
                "contactNumber": str(order.phone) if order.phone else "",
                "contactEmail": order.email or "",
                "contactName": (
                    f"{order.first_name} {order.last_name}".strip()
                ),
                "locationId": shipment.locker_external_id,
            },
            "items": [
                {
                    "id": str(order.id),
                    "name": "voucher",
                    "value": invoice_value,
                    "compartmentSize": shipment.compartment_size,
                    # BoxNow API §3.4 expects parcel weight in
                    # **kilograms** (decimal). Empirically: their voucher
                    # template prints the raw value with a ``kg`` label
                    # and 2-decimal formatting, so 189 g → ``189.00 kg``
                    # (NOT 0.19 kg). We store grams internally for
                    # precision and convert to kilograms here.
                    "weight": _format_parcel_weight_kg(shipment.weight_grams),
                }
            ],
        }

        logger.info(
            "create_shipment_for_order: creating delivery request "
            "for order=%s locker=%s",
            order.id,
            shipment.locker_external_id,
        )
        try:
            response = BoxNowClient().create_delivery_request(payload)
        except BoxNowAPIError as exc:
            if exc.code == _ORDER_NUMBER_CONFLICT:
                # BoxNow already holds a delivery request under this
                # orderNumber: most often our own earlier request whose
                # answer was lost (a read timeout or a 5xx, then this
                # retry). The claim is still ours while we look.
                return cls._take_over_existing_parcel(
                    order, shipment.pk, payload=payload, conflict=exc
                )
            # Say WHICH locker and WHOSE catalogue it came from. A
            # rejected locker is almost always one of two things: an id
            # we never synced, or an id synced from a different BoxNow
            # account. Both are answerable here, and answering them in
            # the log turns a support ticket into a glance.
            known = (
                BoxNowLocker.objects.filter(
                    external_id=shipment.locker_external_id
                )
                .values("id", "is_active", "last_synced_at")
                .first()
            )
            logger.error(
                "BoxNow API error creating delivery request for order %s: %s "
                "(locker=%s partner=%s known_locally=%s)",
                order.id,
                exc,
                shipment.locker_external_id,
                BoxNowClient().partner_id,
                known or "NO — never synced under these credentials",
                extra={
                    "order_id": order.id,
                    "boxnow_code": exc.code,
                    "boxnow_message": exc.message,
                    "boxnow_locker_external_id": shipment.locker_external_id,
                    "boxnow_locker_known_locally": bool(known),
                },
            )
            # A 5xx or a lost answer may have created the parcel: the
            # outcome is uncertain (#690). A refusal says only that THIS
            # request created nothing, not that an earlier one whose
            # answer was lost did not, so it leaves a stamp as it is.
            cls._release_mint_claim(
                shipment.pk,
                last_error=_last_error(exc),
                outcome_uncertain=isinstance(exc, BoxNowRetryableError),
            )
            raise
        except Exception:
            # Not a classified answer: the request may have reached
            # BoxNow. Drop the claim so the next Celery retry can
            # re-acquire it, and keep the outcome uncertain.
            cls._release_mint_claim(shipment.pk, outcome_uncertain=True)
            raise

        delivery_request_id: str = response["id"]
        parcel_id: str = response["parcels"][0]["id"]

        # ---- Phase 3: persist atomically ---------------------------------
        shipment = cls._persist_parcel(
            order,
            shipment.pk,
            delivery_request_id=delivery_request_id,
            parcel_id=parcel_id,
            record={
                "create_response": response,
                "create_request": _audit_envelope(payload),
            },
        )

        sent_notes = payload.get("description", "") or ""
        raw_notes_len = len(order.customer_notes or "")
        # ``notes_truncated`` derives from the post-sanitize length —
        # mirrors AcsService for the same reason.
        logger.info(
            "create_shipment_for_order: parcel minted for order=%s "
            "delivery_request_id=%s parcel_id=%s",
            order.id,
            delivery_request_id,
            parcel_id,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "boxnow",
                "phase": "phase3_minted",
                "delivery_request_id": delivery_request_id,
                "parcel_id": parcel_id,
                "notes_chars_raw": raw_notes_len,
                "notes_chars_sent": len(sent_notes),
                "notes_truncated": len(sent_notes) >= DELIVERY_NOTES_MAX_LEN,
            },
        )
        return shipment

    @classmethod
    def _cancel_for_a_canceled_order(
        cls, order: Order
    ) -> BoxNowShipment | None:
        """Finish the cancel of a canceled order's shipment instead of
        creating its parcel.

        A staff or system order cancel goes on when the courier step is
        refused (``OrderLifecycleService.cancel_attached_shipment`` never raises):
        while a creation of uncertain outcome settles, or one is in
        flight. The order is then CANCELED while its shipment still waits
        for a parcel, and a pending retry of the creation would create one,
        or take over the one BoxNow holds after a P410, and save it live on
        the canceled order. The order's status is the durable record of
        that cancel, so the creation reads it and runs the cancel instead:
        :meth:`cancel_shipment` cancels a parcel BoxNow lists, refuses
        retryably while the creation settles (Celery retries the task),
        and cancels locally once the lookup is authoritative or when no
        creation was ever sent.

        None for an order that is not canceled, and for a shipment that
        already has a parcel, which phase 1 returns unchanged as for any
        order. A cancel that lands after this check, while the creation is
        in flight, is caught by :meth:`_persist_parcel`.
        """
        shipment = (
            BoxNowShipment.objects.select_related("order")
            .filter(order=order)
            .first()
        )
        if (
            shipment is None
            or shipment.order.status != _CANCELED_ORDER_STATUS
            or shipment.has_parcel
        ):
            return None
        return cls._cancel_unsent_shipment(
            shipment,
            reason="The order was canceled before its parcel was created.",
        )

    @classmethod
    def _cancel_unsent_shipment(
        cls, shipment: BoxNowShipment, *, reason: str
    ) -> BoxNowShipment:
        """Cancel a shipment that has no parcel saved, whose order ships
        nothing: a parcel BoxNow lists is cancelled there, none is a local
        cancel (:meth:`cancel_shipment`). See
        :meth:`_cancel_for_a_canceled_order` for what it raises."""
        order = shipment.order
        if shipment.parcel_state != BoxNowParcelState.CANCELED:
            logger.info(
                "create_shipment_for_order: order=%s ships nothing — "
                "cancelling its shipment instead of creating a parcel",
                order.id,
                extra={
                    "order_id": order.id,
                    "shipment_pk": shipment.pk,
                    "carrier": "boxnow",
                },
            )
            try:
                cls.cancel_shipment(shipment, reason=reason)
            except BoxNowRetryableError, BoxNowAuthError:
                # No answer, or the store's credentials refused: nothing
                # was said about the parcel, so the uncertainty stays and
                # the sweep settles it once BoxNow answers again.
                raise
            except BoxNowAPIError as exc:
                # Handed to staff: the refusal is reported once, by the
                # caller, and the sweep must not repeat the cancel.
                cls._end_uncertainty(shipment.pk)
                raise BoxNowCancelRefusedError(
                    exc.status_code,
                    code=exc.code,
                    message=exc.message,
                    details=exc.details,
                    response_text=exc.response_text,
                ) from exc
            shipment.refresh_from_db()
        return shipment

    @staticmethod
    def alert_credentials_refused(
        order_id: int, exc: BoxNowAuthError, *, waiting: int
    ) -> None:
        """Tell staff once that BoxNow refuses the store's credentials
        while creations of uncertain outcome wait to be settled.

        Once per ``BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS`` for the
        store, never per shipment or per run: every waiting shipment fails
        the same way until the credentials are fixed, and each settles by
        itself afterwards.
        """
        from django.core.cache import cache

        from shipping.alerts import alert_admins_shipment_creation_failed

        if not cache.add(
            "boxnow:settle:credentials_refused",
            True,
            timeout=settings.BOXNOW_CREDENTIALS_ALERT_INTERVAL_SECONDS,
        ):
            return
        alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="BoxNow",
            error=(
                f"BoxNow refused the store's credentials (HTTP "
                f"{exc.status_code}) while {waiting} parcel creation(s) of "
                "uncertain outcome waited to be settled"
            ),
            remedy=(
                "Check the store's BoxNow credentials (client id and "
                "secret). The waiting shipments are settled automatically "
                "once BoxNow accepts them."
            ),
        )

    @staticmethod
    def report_cancel_refused(
        order_id: int, error: str, *, refunded_in_full: bool = False
    ) -> None:
        """Tell staff that the parcel of an order that ships nothing (a
        canceled one, or with ``refunded_in_full`` a PROCESSING order whose
        payment all went back) was not canceled.

        The record ``OrderLifecycleService.cancel_attached_shipment`` leaves when
        the courier refuses an order's cancel: an ERROR line (the
        logged-errors alert) and a staff note on the order. Not the
        creation-failed email: nothing is to be created, and its remedy
        ("Create BoxNow parcel now") is the wrong one here.
        """
        from order.models.history import OrderHistory
        from order.models.order import Order

        why = "refunded in full" if refunded_in_full else "canceled"
        logger.error(
            "BoxNow did not cancel the parcel of %s order %s: %s",
            why,
            order_id,
            error,
            extra={"order_id": order_id, "carrier": "boxnow"},
        )
        order = Order.objects.filter(pk=order_id).first()
        if order is not None:
            OrderHistory.log_note(
                order=order,
                note=(
                    f"Order {why}, but BoxNow did not cancel its parcel "
                    f"or could not be asked: {error}. The parcel may still "
                    "be delivered; arrange its return with BoxNow."
                ),
            )

    # ------------------------------------------------------------------
    # settle_uncertain_creation (#712)
    # ------------------------------------------------------------------

    @classmethod
    def settle_uncertain_creation(cls, shipment_pk: int) -> str:
        """Settle a creation whose outcome stayed uncertain past the settle
        time (#712).

        The creation task's retries back off for about 30 seconds, far
        inside ``BOXNOW_CREATION_SETTLE_SECONDS``, so nothing else asks
        BoxNow again once they run out. Once the stamp
        (``metadata['creation_uncertain_at']``) is older than the settle
        time, and no creation is in flight, BoxNow's answer is
        authoritative:

        - an order that ships nothing (``Order.ships_nothing``: canceled,
          or refunded in full): its shipment is cancelled
          (:meth:`_cancel_unsent_shipment`: a parcel BoxNow lists is
          cancelled there, none is a local cancel; staff are told of a
          refund's). A refusal is reported
          to staff (:meth:`report_cancel_refused`) and ends the
          uncertainty, so it is reported once;
        - a live order: the parcel is looked up under the creation's own
          claim. One live ``new`` parcel created for this shipment's terms
          is saved (:meth:`_persist_parcel`); none means nothing was
          created, so the uncertainty ends and staff are told to create it
          unless they were already told of a refusal; anything else is
          left to staff, who are told what BoxNow lists.

        A lookup BoxNow does not answer raises (the next run asks again;
        an outage resolves by itself and is seen by every BoxNow task, so
        no per-shipment count escalates it). A lookup BoxNow refuses would
        be refused on every run, so it is handed to staff at once. Returns
        the outcome: ``not_due``, ``canceled``, ``cancel_refused``,
        ``taken_over``, ``not_created``, ``not_taken_over`` or
        ``lookup_refused``.
        """
        with transaction.atomic():
            shipment = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment_pk)
            )
            metadata = shipment.metadata or {}
            age = cls._seconds_since(metadata.get("creation_uncertain_at"))
            if (
                shipment.has_parcel
                or shipment.parcel_state == BoxNowParcelState.CANCELED
                or age is None
                or age < settings.BOXNOW_CREATION_SETTLE_SECONDS
                or cls._creation_in_flight(metadata) is not None
            ):
                return "not_due"
            # Canceled, or its payment all went back (a full refund leaves
            # the order PROCESSING): BoxNow may hold its parcel, which
            # must not leave, so it is cancelled like a canceled order's.
            order_canceled = shipment.order.ships_nothing
            if not order_canceled:
                # The creation's own claim: no creation runs while BoxNow
                # is asked, and a cancel waits for it.
                shipment.metadata = {
                    **metadata,
                    "mint_started_at": timezone.now().isoformat(),
                }
                shipment.save(update_fields=["metadata", "updated_at"])

        if order_canceled:
            return cls._settle_for_an_order_that_ships_nothing(shipment)
        return cls._settle_for_a_live_order(shipment)

    @classmethod
    def _settle_for_an_order_that_ships_nothing(
        cls, shipment: BoxNowShipment
    ) -> str:
        """The half of :meth:`settle_uncertain_creation` for an order that
        ships nothing (``Order.ships_nothing``: canceled, or refunded in
        full)."""
        shipment = BoxNowShipment.objects.select_related("order").get(
            pk=shipment.pk
        )
        if shipment.has_parcel:
            return "canceled"
        if not shipment.order.ships_nothing:
            # A refund reversed since the decision (taken with no creation
            # claim): the order ships again, and the next run settles it
            # as a live order's creation.
            return "not_due"
        refunded_in_full = shipment.order.status != _CANCELED_ORDER_STATUS
        try:
            cls._cancel_unsent_shipment(
                shipment,
                reason=(
                    "The order's payment was refunded in full before "
                    "its parcel was created."
                    if refunded_in_full
                    else "The order was canceled before its parcel was created."
                ),
            )
        except BoxNowCancelRefusedError as exc:
            cls.report_cancel_refused(
                shipment.order_id,
                exc.message,
                refunded_in_full=refunded_in_full,
            )
            return "cancel_refused"
        if refunded_in_full:
            cls._note_shipment_canceled_for_a_refund(shipment.order)
        return "canceled"

    @staticmethod
    def _note_shipment_canceled_for_a_refund(order: Order) -> None:
        """Tell staff the BOX NOW shipment of an order still PROCESSING was
        canceled because its payment was refunded in full: a refund that
        fails or is reversed makes the order payable again, and nothing
        creates its parcel then but staff."""
        from order.models.history import OrderHistory

        OrderHistory.log_note(
            order=order,
            note=(
                "The BOX NOW shipment was canceled because the order's "
                "payment was refunded in full. If the refund fails or is "
                "reversed and the order is to ship, press “Create BoxNow "
                "parcel now” on its BOX NOW shipment."
            ),
        )

    @classmethod
    def _settle_unless_canceled(cls, shipment_pk: int) -> tuple[bool, bool]:
        """Settle a live order's creation as not taken over, in one step
        under the order's and the shipment's locks, unless the order was
        canceled while the sweep asked BoxNow.

        Returns ``(order_canceled, staff_told)``. Canceled: only the
        sweep's claim is released, for the cancel to run. Live: the claim
        and the stamp are cleared in the same step that saw the order live,
        so no cancel can land between the decision and the settle; the
        caller sends its alert after this commits.
        """
        with transaction.atomic():
            shipment = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment_pk)
            )
            metadata = shipment.metadata or {}
            if shipment.order.ships_nothing:
                shipment.metadata = {**metadata, "mint_started_at": None}
                shipment.save(update_fields=["metadata", "updated_at"])
                return True, False
            told = cls._staff_told_of_the_failure(metadata)
            shipment.metadata = {
                **metadata,
                "mint_started_at": None,
                "creation_uncertain_at": None,
            }
            shipment.save(update_fields=["metadata", "updated_at"])
            return False, told

    @classmethod
    def _settle_for_a_live_order(cls, shipment: BoxNowShipment) -> str:
        """The live-order half of :meth:`settle_uncertain_creation`; the
        caller holds the creation claim."""
        from shipping.alerts import alert_admins_shipment_creation_failed

        order = shipment.order
        try:
            live = cls._live_parcels_at_boxnow(order.id)
        except BoxNowRetryableError, BoxNowAuthError:
            # No answer, or the store's credentials refused: nothing was
            # said about the parcel, so the next run asks again.
            cls._release_mint_claim(shipment.pk)
            raise
        except BoxNowAPIError as exc:
            # A refusal would be the same on every run: staff now.
            cls._end_uncertainty(shipment.pk)
            alert_admins_shipment_creation_failed(
                order_id=order.id,
                carrier="BoxNow",
                error=(
                    "the parcel creation had an uncertain outcome, and BoxNow "
                    f"refused the lookup of the order's parcels: {exc.message}"
                ),
                remedy=(
                    "Check the order's parcels with BoxNow, and press "
                    "“Create BoxNow parcel now” on the order's BoxNow "
                    "shipment only if BoxNow holds none for it."
                ),
            )
            return "lookup_refused"
        except Exception:
            cls._release_mint_claim(shipment.pk)
            raise

        match live:
            case [
                _ListedParcel(parcel_id, BoxNowParcelState.NEW, False, terms)
            ] if terms == cls._shipment_terms(shipment):
                cls._persist_parcel(
                    order,
                    shipment.pk,
                    delivery_request_id=None,
                    parcel_id=parcel_id,
                    record={
                        "adopted_parcel": {
                            "parcel_id": parcel_id,
                            "state": BoxNowParcelState.NEW.value,
                            "adopted_at": timezone.now().isoformat(),
                        },
                    },
                )
                logger.info(
                    "settle_uncertain_creation: order=%s took over parcel_id=%s",
                    order.id,
                    parcel_id,
                    extra={"order_id": order.id, "carrier": "boxnow"},
                )
                return "taken_over"
            case _:
                pass

        # A take-over above re-reads the order itself (_persist_parcel);
        # anything else is decided for an order that may have been
        # canceled while BoxNow answered, in one locked step.
        canceled, told = cls._settle_unless_canceled(shipment.pk)
        if canceled:
            shipment.refresh_from_db()
            return cls._settle_for_an_order_that_ships_nothing(shipment)

        match live:
            case []:
                if not told:
                    alert_admins_shipment_creation_failed(
                        order_id=order.id,
                        carrier="BoxNow",
                        error=(
                            "the parcel creation had an uncertain outcome "
                            "and BoxNow lists no parcel for the order after "
                            "the settle time, so none was created"
                        ),
                        remedy=(
                            "Press “Create BoxNow parcel now” on the order's "
                            "BoxNow shipment."
                        ),
                    )
                return "not_created"
            case _:
                listed = ", ".join(
                    f"{parcel.parcel_id} ({parcel.state})" for parcel in live
                )
                alert_admins_shipment_creation_failed(
                    order_id=order.id,
                    carrier="BoxNow",
                    error=(
                        "the parcel creation had an uncertain outcome, and "
                        f"BoxNow lists parcels for the order ({listed}) that "
                        "are not one new parcel created for this shipment's "
                        "terms, so none was taken over"
                    ),
                    remedy=(
                        "Check the order's parcels with BoxNow, and press "
                        "“Create BoxNow parcel now” on the order's BoxNow "
                        "shipment only if BoxNow holds none for it."
                    ),
                )
                return "not_taken_over"

    @staticmethod
    def _shipment_terms(shipment: BoxNowShipment) -> dict[str, Any]:
        """This shipment's terms as :func:`_delivery_terms` reads them from
        a creation payload, to compare with a listed parcel's."""
        return _delivery_terms(
            {
                "destination": {"locationId": shipment.locker_external_id},
                "paymentMode": shipment.payment_mode,
                "amountToBeCollected": str(
                    shipment.amount_to_be_collected.amount
                ),
            }
        )

    @staticmethod
    def _staff_told_of_the_failure(metadata: dict) -> bool:
        """Whether staff were alerted about the last creation failure, as
        :meth:`record_staff_alerted` recorded it. Read from the record,
        never from a status range: the creation task alerts on every
        ``BoxNowAPIError`` it does not retry, an unreadable answer (status
        200) and an auth failure with a 5xx included."""
        last_error = metadata.get("last_error")
        return (
            isinstance(last_error, dict)
            and last_error.get("staff_alerted") is True
        )

    @staticmethod
    def record_staff_alerted(order_id: int) -> None:
        """Mark the order's shipment's ``last_error`` as one staff were
        alerted about, so the sweep does not alert about it again."""
        with transaction.atomic():
            shipment = (
                BoxNowShipment.objects.select_for_update()
                .filter(order_id=order_id)
                .first()
            )
            if shipment is None:
                return
            last_error = (shipment.metadata or {}).get("last_error")
            if not isinstance(last_error, dict):
                return
            shipment.metadata = {
                **shipment.metadata,
                "last_error": {**last_error, "staff_alerted": True},
            }
            shipment.save(update_fields=["metadata", "updated_at"])

    @staticmethod
    def _end_uncertainty(shipment_pk: int) -> None:
        """Clear the uncertainty stamp and the claim: the creation is
        settled, or handed to staff."""
        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            shipment.metadata = {
                **(shipment.metadata or {}),
                "mint_started_at": None,
                "creation_uncertain_at": None,
            }
            shipment.save(update_fields=["metadata", "updated_at"])

    @classmethod
    def _release_mint_claim(
        cls,
        shipment_pk: int,
        *,
        last_error: dict | None = None,
        outcome_uncertain: bool = False,
    ) -> None:
        """Drop the mint claim after a Phase-2 failure.

        Best-effort — uses an inner ``select_for_update`` so a healthy
        worker that grabbed the lock between Phase 1 and Phase 3 isn't
        clobbered. ``last_error`` is stashed for ops diagnostics when
        the failure is a non-retryable BoxNow API error.

        ``outcome_uncertain`` stamps ``metadata['creation_uncertain_at']``:
        the request may have created a parcel BoxNow does not list yet
        (#690). Nothing here clears a stamp. A refusal proves only that
        its own request created nothing, never that an earlier request
        whose answer was lost did not (nothing documents that BoxNow
        checks P410 before an auth or a validation answer, and the token
        call answers any non-200, a 5xx included, with
        ``BoxNowAuthError``). Only a parcel saved or found ends it, or the
        settle time: while the stamp is younger than
        ``BOXNOW_CREATION_SETTLE_SECONDS`` a cancel does not trust an empty
        lookup (:meth:`_cancel_unrecorded_parcel`).
        """
        with transaction.atomic():
            shipment = (
                BoxNowShipment.objects.select_for_update()
                .filter(pk=shipment_pk)
                .first()
            )
            if shipment is None:
                return
            update: dict[str, Any] = {"mint_started_at": None}
            if last_error is not None:
                update["last_error"] = last_error
            if outcome_uncertain:
                update["creation_uncertain_at"] = timezone.now().isoformat()
            shipment.metadata = {**shipment.metadata, **update}
            shipment.save(update_fields=["metadata", "updated_at"])

    @staticmethod
    def _seconds_since(stamp: Any) -> float | None:
        """Seconds since an ISO timestamp, None when unset or unreadable."""
        if not stamp:
            return None
        started = parse_datetime(str(stamp))
        if started is None:
            return None
        if started.tzinfo is None:
            started = timezone.make_aware(started)
        return (timezone.now() - started).total_seconds()

    @classmethod
    def _claim_age(cls, metadata: dict) -> float | None:
        """Seconds since ``metadata['mint_started_at']``, None when unset."""
        return cls._seconds_since(metadata.get("mint_started_at"))

    @classmethod
    def _creation_in_flight(cls, metadata: dict) -> float | None:
        """The age of a claim younger than the TTL, else None."""
        age = cls._claim_age(metadata)
        if age is not None and age < cls._MINT_CLAIM_TTL_SECONDS:
            return age
        return None

    @classmethod
    def _creation_unsettled(cls, metadata: dict) -> float | None:
        """The age of a creation of uncertain outcome
        (``metadata['creation_uncertain_at']``) still younger than
        ``BOXNOW_CREATION_SETTLE_SECONDS``, else None. Past it, a lookup by
        ``orderNumber`` is taken as BoxNow's answer (#690)."""
        age = cls._seconds_since(metadata.get("creation_uncertain_at"))
        if age is not None and age < settings.BOXNOW_CREATION_SETTLE_SECONDS:
            return age
        return None

    @classmethod
    def _persist_parcel(
        cls,
        order: Order,
        shipment_pk: int,
        *,
        delivery_request_id: str | None,
        parcel_id: str,
        record: dict[str, Any],
    ) -> BoxNowShipment:
        """Phase 3 of a creation: save the parcel BoxNow holds for us.

        ``record`` is merged into ``metadata`` (what BoxNow answered, what
        was sent). Re-reads the row under its lock: a row that already
        holds this parcel is returned unchanged, and one that holds a
        different parcel (another worker raced past the claim TTL) keeps
        it and records ours under ``orphan_delivery_requests`` for manual
        reconciliation.

        A row cancelled while BoxNow answered (a cancel once the claim's
        TTL ran out), or whose order was canceled meanwhile (an order
        cancel goes on when the courier step is refused), is CANCELED and
        stays so: the parcel is recorded under
        ``metadata['minted_after_cancel']`` and, with the lock released,
        cancelled at BoxNow (:meth:`_cancel_parcel_minted_after_cancel`).

        Every branch knows the creation's outcome, so each clears
        ``metadata['creation_uncertain_at']`` (#690).
        """
        with transaction.atomic():
            shipment = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment_pk)
            )
            if shipment.parcel_id == parcel_id:
                # Saved already (another path got there first): the
                # outcome is known here too, so the claim and any
                # uncertainty stamp go, as in every branch below.
                metadata = shipment.metadata or {}
                if metadata.get("mint_started_at") or metadata.get(
                    "creation_uncertain_at"
                ):
                    shipment.metadata = {
                        **metadata,
                        "mint_started_at": None,
                        "creation_uncertain_at": None,
                    }
                    shipment.save(update_fields=["metadata", "updated_at"])
                return shipment

            # The order row is locked first (lock_with_order), so an
            # order cancel still in its transaction is waited for and then
            # seen.
            # Canceled, or refunded in full, meanwhile (Order.ships_nothing).
            order_canceled = shipment.order.ships_nothing
            canceled_meanwhile = (
                shipment.parcel_state == BoxNowParcelState.CANCELED
                or order_canceled
            )
            refunded_in_full = (
                order_canceled
                and shipment.order.status != _CANCELED_ORDER_STATUS
            )
            if canceled_meanwhile:
                logger.warning(
                    "create_shipment_for_order: shipment=%s (order=%s) or "
                    "its order was %s while BoxNow created parcel_id=%s — "
                    "keeping the cancel and cancelling the parcel at BoxNow.",
                    shipment.pk,
                    order.id,
                    "refunded in full" if refunded_in_full else "canceled",
                    parcel_id,
                )
                shipment.metadata = {
                    **shipment.metadata,
                    "minted_after_cancel": [
                        *shipment.metadata.get("minted_after_cancel", []),
                        {
                            "delivery_request_id": delivery_request_id,
                            "parcel_id": parcel_id,
                            "minted_at": timezone.now().isoformat(),
                        },
                    ],
                    "mint_started_at": None,
                    "creation_uncertain_at": None,
                }
                if shipment.parcel_state == BoxNowParcelState.CANCELED:
                    shipment.save(update_fields=["metadata", "updated_at"])
                else:
                    # The order was canceled, its shipment not yet: record
                    # it, so no later creation treats the row as waiting.
                    cls._record_cancel(
                        shipment,
                        reason=(
                            "The order's payment was refunded in full while "
                            "BoxNow created its parcel."
                            if refunded_in_full
                            else "The order was canceled while BoxNow "
                            "created its parcel."
                        ),
                    )
                    if refunded_in_full:
                        cls._note_shipment_canceled_for_a_refund(shipment.order)

            elif shipment.parcel_id:
                logger.error(
                    "create_shipment_for_order: race detected for order=%s "
                    "— another worker persisted parcel_id=%s while we "
                    "minted %s. Recording orphan for ops review.",
                    order.id,
                    shipment.parcel_id,
                    parcel_id,
                )
                orphans = shipment.metadata.get("orphan_delivery_requests", [])
                orphans.append(
                    {
                        "delivery_request_id": delivery_request_id,
                        "parcel_id": parcel_id,
                        "minted_at": timezone.now().isoformat(),
                    }
                )
                shipment.metadata = {
                    **shipment.metadata,
                    "orphan_delivery_requests": orphans,
                    "mint_started_at": None,
                    "creation_uncertain_at": None,
                }
                shipment.save(update_fields=["metadata", "updated_at"])
                return shipment

            else:
                shipment.delivery_request_id = delivery_request_id
                shipment.parcel_id = parcel_id
                shipment.parcel_state = BoxNowParcelState.NEW
                shipment.last_event_at = timezone.now()
                shipment.metadata = {
                    **shipment.metadata,
                    **record,
                    "last_error": None,
                    "mint_started_at": None,
                    "creation_uncertain_at": None,
                }
                shipment.save(
                    update_fields=[
                        "delivery_request_id",
                        "parcel_id",
                        "parcel_state",
                        "last_event_at",
                        "metadata",
                        "updated_at",
                    ]
                )

                # ``add_tracking_info`` issues its own save inside this txn.
                order.add_tracking_info(
                    tracking_number=parcel_id,
                    shipping_carrier="boxnow",
                )
                cls._advance_pending_order_to_processing(order)

        if canceled_meanwhile:
            return cls._cancel_parcel_minted_after_cancel(
                shipment_pk,
                delivery_request_id=delivery_request_id,
                parcel_id=parcel_id,
            )
        return shipment

    @classmethod
    def _cancel_parcel_minted_after_cancel(
        cls,
        shipment_pk: int,
        *,
        delivery_request_id: str | None,
        parcel_id: str,
    ) -> BoxNowShipment:
        """Cancel at BoxNow a parcel created for a shipment cancelled meanwhile.

        Runs with no lock held, then records the outcome on the
        ``minted_after_cancel`` entry :meth:`_persist_parcel` wrote:
        ``canceled_at_boxnow`` when BoxNow accepted the cancel, otherwise
        ``cancel_error``, and the parcel is also recorded under
        ``orphan_delivery_requests`` for ops to reconcile. The row stays
        CANCELED either way.
        """
        error = ""
        try:
            BoxNowClient().cancel_parcel(parcel_id)
        except BoxNowError as exc:
            error = str(exc)
            logger.error(
                "create_shipment_for_order: BoxNow parcel_id=%s was created "
                "for canceled shipment=%s and could not be canceled at "
                "BoxNow: %s. Recorded as an orphan for ops review.",
                parcel_id,
                shipment_pk,
                exc,
            )

        with transaction.atomic():
            shipment = BoxNowShipment.objects.select_for_update().get(
                pk=shipment_pk
            )
            outcome = (
                {"cancel_error": error}
                if error
                else {"canceled_at_boxnow": timezone.now().isoformat()}
            )
            minted = [
                {**entry, **outcome}
                if entry.get("parcel_id") == parcel_id
                else entry
                for entry in shipment.metadata.get("minted_after_cancel", [])
            ]
            metadata = {**shipment.metadata, "minted_after_cancel": minted}
            if error:
                metadata["orphan_delivery_requests"] = [
                    *shipment.metadata.get("orphan_delivery_requests", []),
                    {
                        "delivery_request_id": delivery_request_id,
                        "parcel_id": parcel_id,
                        "minted_at": timezone.now().isoformat(),
                        "cancel_error": error,
                    },
                ]
            shipment.metadata = metadata
            shipment.save(update_fields=["metadata", "updated_at"])
        return shipment

    @classmethod
    def _take_over_existing_parcel(
        cls,
        order: Order,
        shipment_pk: int,
        *,
        payload: dict[str, Any],
        conflict: BoxNowAPIError,
    ) -> BoxNowShipment:
        """Answer a P410 on creation by taking over BoxNow's parcel.

        P410: "You are trying to create a delivery request for order ID
        that has already been created" (API Manual v7.2, §5, p. 21). The
        delivery request is looked up by ``orderNumber`` (§6.5.3, p. 45)
        and exactly one live ``new`` parcel is saved as this shipment's,
        as if the lost answer had arrived. The listing row carries no
        delivery-request id (partner-api-1.68.yaml, ``DeliveryRequest``),
        so ``delivery_request_id`` stays empty; only the id and the state
        are kept, because the row also carries the recipient's contact
        details.

        Anything else is the refusal it was: no parcel listed, only
        canceled ones (a re-issue under the same ``orderNumber``), one
        past ``new`` or several live ones raise the P410 with what the
        lookup found, for staff. A lookup that fails raises its own error
        (a ``BoxNowRetryableError`` lets the task try again). The claim
        from phase 1 is held until then and released on every failure.

        Every path that saves no parcel stamps the creation uncertain
        (#690): the P410 proves BoxNow holds a request under the
        ``orderNumber``, and a parcel the lookup does not list yet (a
        worker that died between the POST and phase 3 left no stamp of
        its own) must not let a cancel trust an empty lookup. One exception:
        when BoxNow lists nothing live and every parcel it lists is a
        canceled one this shipment recorded before "Create BoxNow parcel
        now" reset it (``metadata['previous_parcels']``), the conflict has
        that known cause (the documented reissue case) and is not stamped,
        or every reissue attempt would block a cancel of a shipment that
        was never created. A canceled parcel the shipment never recorded
        proves no such thing: something unknown used the ``orderNumber``.
        """
        try:
            listed = cls._parcels_at_boxnow(order.id)
        except BoxNowAPIError as exc:
            logger.warning(
                "create_shipment_for_order: BoxNow answered P410 for "
                "order=%s and the lookup by orderNumber failed: %s",
                order.id,
                exc,
                extra={"order_id": order.id, "boxnow_code": exc.code},
            )
            cls._release_mint_claim(
                shipment_pk,
                last_error=_last_error(exc),
                outcome_uncertain=True,
            )
            raise
        except Exception:
            cls._release_mint_claim(shipment_pk, outcome_uncertain=True)
            raise

        live = [p for p in listed if p.state != BoxNowParcelState.CANCELED]
        match live:
            case [
                _ListedParcel(parcel_id, BoxNowParcelState.NEW, False, terms)
            ]:
                # BoxNow's parcel goes where the request that created it
                # said. A shipment changed since (staff picked another
                # locker, then dispatched again) must not show its new
                # terms on a parcel bound for the old ones.
                if differs := [
                    f"{field} {terms[field]} at BoxNow, {value} here"
                    for field, value in _delivery_terms(payload).items()
                    if terms[field] != value
                ]:
                    cls._refuse_take_over(
                        order,
                        shipment_pk,
                        conflict=conflict,
                        reason=(
                            f"its parcel {parcel_id} was created for other "
                            f"terms than this shipment's ({'; '.join(differs)})"
                            ", so it is not taken over"
                        ),
                    )
            case _:
                found = (
                    ", ".join(
                        f"{parcel.parcel_id} ({parcel.state}"
                        + (
                            ", cancel requested"
                            if parcel.cancelation_requested
                            else ""
                        )
                        + ")"
                        for parcel in live
                    )
                    or "none that is not canceled"
                )
                cls._refuse_take_over(
                    order,
                    shipment_pk,
                    conflict=conflict,
                    reason=(
                        "it lists no single new parcel to take over (live "
                        f"parcels: {found})"
                    ),
                    outcome_uncertain=not cls._conflict_is_a_reissue(
                        shipment_pk, listed
                    ),
                )

        shipment = cls._persist_parcel(
            order,
            shipment_pk,
            delivery_request_id=None,
            parcel_id=parcel_id,
            record={
                "adopted_parcel": {
                    "parcel_id": parcel_id,
                    "state": BoxNowParcelState.NEW.value,
                    "adopted_at": timezone.now().isoformat(),
                },
                "create_request": _audit_envelope(payload),
            },
        )
        logger.info(
            "create_shipment_for_order: BoxNow answered P410 for order=%s; "
            "took over its parcel_id=%s",
            order.id,
            parcel_id,
            extra={
                "order_id": order.id,
                "shipment_pk": shipment.pk,
                "carrier": "boxnow",
                "phase": "phase3_adopted",
                "parcel_id": parcel_id,
            },
        )
        return shipment

    @classmethod
    def _refuse_take_over(
        cls,
        order: Order,
        shipment_pk: int,
        *,
        conflict: BoxNowAPIError,
        reason: str,
        outcome_uncertain: bool = True,
    ) -> NoReturn:
        """Raise the P410 as the refusal it is, saying why; free the claim
        and, unless the conflict has a known cause, stamp the creation
        uncertain (see :meth:`_take_over_existing_parcel`)."""
        refusal = BoxNowAPIError(
            conflict.status_code,
            code=conflict.code,
            message=(
                f"{conflict.message} BoxNow already holds a delivery request "
                f"under orderNumber {_order_number(order.id)}, and {reason}."
            ),
            response_text=conflict.response_text,
        )
        logger.error(
            "create_shipment_for_order: %s",
            refusal,
            extra={"order_id": order.id, "boxnow_code": conflict.code},
        )
        cls._release_mint_claim(
            shipment_pk,
            last_error=_last_error(refusal),
            outcome_uncertain=outcome_uncertain,
        )
        raise refusal from conflict

    @staticmethod
    def _conflict_is_a_reissue(
        shipment_pk: int, listed: list[_ListedParcel]
    ) -> bool:
        """Whether every parcel BoxNow lists is a canceled one this shipment
        had before it was reset for a reissue (``previous_parcels``)."""
        previous = {
            str(entry.get("parcel_id"))
            for entry in (
                BoxNowShipment.objects.filter(pk=shipment_pk)
                .values_list("metadata", flat=True)
                .first()
                or {}
            ).get("previous_parcels", [])
            if entry.get("parcel_id")
        }
        return bool(listed) and all(
            parcel.state == BoxNowParcelState.CANCELED
            and parcel.parcel_id in previous
            for parcel in listed
        )

    @classmethod
    def _live_parcels_at_boxnow(cls, order_id: int) -> list[_ListedParcel]:
        """The parcels BoxNow holds under this order's ``orderNumber`` that
        are not ``canceled`` (:meth:`_parcels_at_boxnow`)."""
        return [
            parcel
            for parcel in cls._parcels_at_boxnow(order_id)
            if parcel.state != BoxNowParcelState.CANCELED
        ]

    @classmethod
    def _parcels_at_boxnow(cls, order_id: int) -> list[_ListedParcel]:
        """Every parcel BoxNow lists under this order's ``orderNumber``.

        ``GET /api/v1/parcels?orderNumber=`` (API Manual v7.2, §6.5.3,
        p. 45: "Return only parcels related to this order number"), never
        ``q``, which a server account may not use (P417, §5, p. 22).

        - Asked once per payment mode: ``paymentMode`` has "Default
          value: prepaid" (§6.5.3; partner-api-1.68.yaml, ``PaymentMode``),
          so a lookup naming none would not list a COD parcel.
        - Each answer is read page by page through ``pagination.next``
          ("Token to use to get to the next page"; ``limit`` defaults to
          50), until a page names no next one or one already read.
        - ``canceled`` parcels are listed too (:meth:`_live_parcels_at_boxnow`
          leaves them out). One whose cancel was only requested is flagged:
          ``cancelationRequested`` is "True if you or system administrator
          had requested parcel cancelation", and nothing says BoxNow carried
          the cancel out.

        Raises the client's error when BoxNow does not answer, and a
        ``BoxNowAPIError`` when an answer cannot be read: "cannot tell"
        is never "nothing there".
        """
        client = BoxNowClient()
        order_number = _order_number(order_id)
        listed: dict[str, _ListedParcel] = {}
        for mode in BoxNowPaymentMode.values:
            page_token: str | None = None
            pages_read: set[str] = set()
            while True:
                answer = client.get_parcel_info(
                    order_number=order_number,
                    payment_mode=mode,
                    page_token=page_token,
                )
                rows = answer.get("data")
                if not isinstance(rows, list):
                    raise BoxNowAPIError(
                        200,
                        message=(
                            "BoxNow answered the parcel lookup for "
                            f"orderNumber {order_number} without a parcel "
                            "list."
                        ),
                    )
                for row in rows:
                    parcel = cls._listed_parcel(row, order_number)
                    listed[parcel.parcel_id] = parcel
                pagination = answer.get("pagination")
                next_token = (
                    pagination.get("next")
                    if isinstance(pagination, dict)
                    else None
                )
                if not next_token or str(next_token) in pages_read:
                    break
                page_token = str(next_token)
                pages_read.add(page_token)
        return list(listed.values())

    @staticmethod
    def _listed_parcel(row: Any, order_number: str) -> _ListedParcel:
        """One row of the parcel lookup; a refusal when it cannot be read."""
        try:
            parcel_id = str(row["id"])
            state = BoxNowParcelState.from_webhook_event(str(row["state"]))
        except (KeyError, TypeError, ValueError) as exc:
            # Not the row itself: it carries the recipient's contact
            # details, and this message reaches logs and metadata.
            raise BoxNowAPIError(
                200,
                message=(
                    "BoxNow answered the parcel lookup for orderNumber "
                    f"{order_number} with a parcel whose id or state cannot "
                    f"be read ({exc!r})."
                ),
            ) from exc
        return _ListedParcel(
            parcel_id=parcel_id,
            state=state,
            cancelation_requested=bool(row.get("cancelationRequested")),
            terms=_delivery_terms(row.get("deliveryRequest")),
        )

    # ------------------------------------------------------------------
    # cancel_shipment
    # ------------------------------------------------------------------

    @staticmethod
    def can_cancel_shipment(shipment: BoxNowShipment) -> bool:
        """Whether BoxNow would still accept a cancel of this parcel.

        Local data only. BoxNow only cancels a parcel in the ``NEW``
        state; a shipment with no ``parcel_id`` is either local only or
        asked about at BoxNow by :meth:`cancel_shipment`, which may still
        refuse it, and an already CANCELED parcel has nothing left to
        refuse. This is the one rule :meth:`cancel_shipment` enforces
        before it calls BoxNow and the order's ``canBeCanceled`` flag
        reads.
        """
        return not shipment.parcel_id or shipment.parcel_state in (
            BoxNowParcelState.NEW,
            BoxNowParcelState.CANCELED,
        )

    @classmethod
    def cancel_shipment(
        cls, shipment: BoxNowShipment, *, reason: str = ""
    ) -> None:
        """
        Cancel a BoxNow parcel delivery.

        BoxNow only permits cancellation while the parcel is in the
        ``NEW`` state (error P420 otherwise). We mirror that guard
        locally (:meth:`can_cancel_shipment`) so we never make an API
        call that BoxNow would reject, and so the caller gets a clear
        error message. Cancelling a shipment that is already CANCELED,
        sent to BoxNow or not, is a no-op that changes nothing, as BoxNow
        treats a canceled parcel, so a retry after a partly failed cancel
        goes through.

        Three-phase design — same shape as ``create_shipment_for_order``
        — so the BoxNow API call doesn't happen with a row lock held.
        Without it, a slow BoxNow response under
        ``idle_in_transaction_session_timeout=10000ms`` would abort
        the txn AFTER BoxNow had already cancelled the parcel,
        leaving the DB showing parcel_state=NEW while BoxNow had
        marked it CANCELED — subsequent retries would hit P420
        ("not in cancellable state") and surface that as a real error.

        Phase 1 — short atomic: lock + state guard + parcel_id read.
        Phase 2 — API call without lock or transaction.
        Phase 3 — short atomic: lock again, persist cancellation.

        A shipment with no ``parcel_id`` cancels locally only when its
        creation was never sent (:func:`_creation_attempted`). One that
        was sent may have a parcel at BoxNow whose answer was lost, so
        :meth:`_cancel_unrecorded_parcel` asks BoxNow first (#606).

        Args:
            shipment: The ``BoxNowShipment`` to cancel.
            reason:   Human-readable reason for the cancellation
                      (stored in ``shipment.metadata["cancellations"]``).

        Raises:
            BoxNowAPIError: Shipment has a ``parcel_id`` but is not in
                the ``NEW`` state (P420), BoxNow holds a parcel for the
                order that it would not cancel, or the lookup by
                ``orderNumber`` was refused or unreadable.
            BoxNowAPIError: BoxNow API rejected the request.
            BoxNowRetryableError: BoxNow gave no answer, or a creation of
                the parcel is in flight.
        """
        # ---- Phase 1: state guard + parcel_id snapshot ------------------
        with transaction.atomic():
            locked: BoxNowShipment = (
                BoxNowShipment.objects.select_for_update().get(pk=shipment.pk)
            )
            parcel_id = locked.parcel_id
            reset_mark = (locked.metadata or {}).get("reset_for_reissue_at")

            # Already canceled (a webhook, an earlier cancel that the
            # caller then failed to finish, a retried order cancel):
            # nothing left to do, with or without a parcel_id. BoxNow:
            # "Canceling a canceled parcel has no effect" (API Manual
            # v7.2, §3.7). Checked first, or a shipment BoxNow never
            # received moved ``cancel_requested_at`` and logged one more
            # cancellation on every repeat, and the state guard below
            # read CANCELED as "past NEW" and refused a parcel that is
            # exactly as canceled as asked.
            if locked.parcel_state == BoxNowParcelState.CANCELED:
                return

            order_id = locked.order_id
            if not parcel_id:
                # A creation never sent (the canonical ``pending_creation``
                # case: an online order never paid, so the creation task
                # never ran) left nothing at BoxNow: mark CANCELED
                # locally, no API call. Prod order 76 (2026-05-21): the
                # admin form-save cancel of such an order used to store a
                # confusing ``BoxNow API 409 [P420]`` in the order's
                # ``metadata.cancellation.shipment_cancel.error``.
                if not _creation_attempted(locked.metadata or {}):
                    logger.info(
                        "cancel_shipment: shipment=%s has no parcel_id and "
                        "its creation was never sent — marking CANCELED "
                        "locally without an API call.",
                        shipment.pk,
                        extra={
                            "shipment_pk": shipment.pk,
                            "order_id": order_id,
                            "carrier": "boxnow",
                        },
                    )
                    cls._record_cancel(
                        locked,
                        reason=reason,
                        note="no parcel_id — local-only cancel",
                    )
                    return
                # A creation that was sent may have created a parcel
                # whose answer was lost: BoxNow is asked below, with no
                # lock held. While one is still in flight its outcome is
                # unknown, so the cancel waits for it.
                if (
                    age := cls._creation_in_flight(locked.metadata)
                ) is not None:
                    raise BoxNowBusyError(
                        409,
                        message=(
                            f"A BoxNow parcel for order {order_id} is being "
                            f"created right now (started {age:.1f}s ago). "
                            "Cancel again once it is done."
                        ),
                    )

            # State guard: parcel_id is set, so a real BoxNow-side
            # parcel exists. BoxNow only allows cancellation from
            # the NEW state — refuse remote cancel for anything else.
            elif not cls.can_cancel_shipment(locked):
                raise BoxNowAPIError(
                    409,
                    code="P420",
                    message=(
                        "Parcel not cancellable in current state "
                        f"({locked.parcel_state!r}). "
                        "BoxNow only permits cancellation from the NEW state."
                    ),
                )

        if not parcel_id:
            cls._cancel_unrecorded_parcel(
                shipment,
                order_id=order_id,
                reason=reason,
                reset_mark=reset_mark,
            )
            return

        # ---- Phase 2: API call (no transaction, no lock) ----------------
        logger.info(
            "cancel_shipment: cancelling parcel_id=%s reason=%r",
            parcel_id,
            reason,
        )
        BoxNowClient().cancel_parcel(parcel_id)

        # ---- Phase 3: persist cancellation atomically -------------------
        with transaction.atomic():
            locked = BoxNowShipment.objects.select_for_update().get(
                pk=shipment.pk
            )

            # Idempotency: if a webhook beat us to it (BoxNow's own
            # cancellation event), the row is already CANCELED — fine.
            if locked.parcel_state == BoxNowParcelState.CANCELED:
                logger.info(
                    "cancel_shipment: parcel_id=%s was already marked "
                    "CANCELED locally — skipping persist phase.",
                    parcel_id,
                )
                return

            cls._record_cancel(locked, reason=reason)

        logger.info(
            "cancel_shipment: parcel_id=%s cancelled successfully",
            parcel_id,
        )

    @classmethod
    def _cancel_unrecorded_parcel(
        cls,
        shipment: BoxNowShipment,
        *,
        order_id: int,
        reason: str,
        reset_mark: str | None,
    ) -> None:
        """Cancel a shipment whose creation was sent but left no parcel_id.

        The creation may have reached BoxNow and lost its answer, so the
        parcel BoxNow holds under the order's ``orderNumber`` is looked up
        (API Manual v7.2, §6.5.3) and cancelled by its id, the only cancel
        BoxNow has (``POST /api/v1/parcels/{id}:cancel``, §3.7, §6.5.2).
        Nothing live there (no parcel, or only ``canceled`` ones) is a
        local cancel; a parcel whose cancel was only requested is live.
        One live parcel past ``new`` is refused as BoxNow would refuse it
        ("You can only cancel a parcel label when the status of a parcel
        is "New"", §3.7, p. 15; P420, §5); several live parcels are
        refused for staff to sort out. A lookup that fails raises its
        error with what was being done: the cancel is refused, never
        taken as done.

        No lock is held across the two calls. The row is read again under
        its lock afterwards, and the decision is re-checked against it: a
        creation that saved a parcel meanwhile sends the cancel down the
        usual path, and a claim taken meanwhile refuses.

        Nothing live is a local cancel only once the creation has settled:
        while a creation of uncertain outcome is younger than
        ``BOXNOW_CREATION_SETTLE_SECONDS`` (:meth:`_creation_unsettled`),
        BoxNow may hold a parcel it does not list yet, so the cancel is
        refused retryably (#690).
        """
        # ---- Phase 2: ask BoxNow (no transaction, no lock) --------------
        try:
            live = cls._live_parcels_at_boxnow(order_id)
        except BoxNowAPIError as exc:
            logger.warning(
                "cancel_shipment: shipment=%s has no parcel_id, its creation "
                "was sent, and BoxNow could not be asked about orderNumber "
                "%s: %s",
                shipment.pk,
                _order_number(order_id),
                exc,
                extra={"shipment_pk": shipment.pk, "order_id": order_id},
            )
            raise type(exc)(
                exc.status_code,
                code=exc.code,
                message=(
                    f"Could not ask BoxNow whether it holds a parcel for "
                    f"order {order_id}, whose creation was sent: "
                    f"{exc.message} The shipment was not canceled."
                ),
                response_text=exc.response_text,
            ) from exc

        found: str | None
        match live:
            case []:
                found = None
            case [_ListedParcel(found, BoxNowParcelState.NEW)]:
                # A parcel whose cancel was only requested is cancelled
                # again: "Canceling a canceled parcel has no effect"
                # (§3.7), and a refusal stops the local cancel.
                pass
            case [_ListedParcel(other, state)]:
                raise BoxNowAPIError(
                    409,
                    code="P420",
                    message=(
                        f"BoxNow holds parcel {other} for order {order_id} "
                        f"in state '{state}'. BoxNow only permits "
                        "cancellation from the NEW state."
                    ),
                )
            case _:
                raise BoxNowAPIError(
                    409,
                    message=(
                        f"BoxNow holds {len(live)} live parcels for order "
                        f"{order_id} ("
                        + ", ".join(parcel.parcel_id for parcel in live)
                        + "). Cancel them with BoxNow."
                    ),
                )

        if found is not None:
            logger.info(
                "cancel_shipment: shipment=%s has no parcel_id; BoxNow holds "
                "parcel_id=%s under its orderNumber — cancelling it",
                shipment.pk,
                found,
            )
            BoxNowClient().cancel_parcel(found)

        # ---- Phase 3: re-read under the lock and record ---------------
        with transaction.atomic():
            locked = BoxNowShipment.objects.select_for_update().get(
                pk=shipment.pk
            )
            if locked.parcel_state == BoxNowParcelState.CANCELED:
                return
            # Staff reset the shipment for a new parcel while BoxNow was
            # asked (another cancel recorded it first). Writing the parcel
            # found here and CANCELED would undo that reset.
            if (locked.metadata or {}).get(
                "reset_for_reissue_at"
            ) != reset_mark:
                raise BoxNowBusyError(
                    409,
                    message=(
                        f"BoxNow shipment {shipment.pk} was reset for a new "
                        "parcel while BoxNow was being asked, so it was left "
                        "as it is. Cancel again if the order is still to be "
                        "cancelled."
                    ),
                )
            stored_meanwhile = bool(locked.parcel_id) and (
                locked.parcel_id != found
            )
            if not stored_meanwhile:
                age = cls._creation_in_flight(locked.metadata)
                if found is None and age is not None:
                    raise BoxNowBusyError(
                        409,
                        message=(
                            f"A BoxNow parcel for order {order_id} started "
                            f"being created {age:.1f}s ago, while BoxNow "
                            "was being asked. Cancel again once it is done."
                        ),
                    )
                # A creation of uncertain outcome may have made a parcel
                # BoxNow does not list yet: until it settles, an empty
                # lookup proves nothing (#690).
                unsettled = cls._creation_unsettled(locked.metadata)
                if found is None and unsettled is not None:
                    raise BoxNowBusyError(
                        409,
                        message=(
                            f"A BoxNow parcel creation for order {order_id} "
                            f"{unsettled:.0f}s ago has an uncertain outcome "
                            "and BoxNow lists no parcel for it yet. The "
                            "shipment was not canceled: cancel again in "
                            "a few minutes."
                        ),
                    )
                if found is not None:
                    locked.parcel_id = found
                    locked.metadata = {
                        **locked.metadata,
                        "creation_uncertain_at": None,
                    }
                cls._record_cancel(
                    locked,
                    reason=reason,
                    note=(
                        "no parcel_id — parcel found under the orderNumber "
                        "and canceled at BoxNow"
                        if found is not None
                        else "no parcel_id — BoxNow holds no live parcel "
                        "under the orderNumber; local-only cancel"
                    ),
                )

        if stored_meanwhile:
            # The creation saved its parcel after we looked: that parcel
            # is the one to cancel, through the usual path.
            cls.cancel_shipment(shipment, reason=reason)

    @staticmethod
    def _record_cancel(
        locked: BoxNowShipment, *, reason: str, note: str = ""
    ) -> None:
        """Mark a row CANCELED and log the cancellation; the caller locks."""
        locked.cancel_requested_at = timezone.now()
        locked.parcel_state = BoxNowParcelState.CANCELED
        entry: dict[str, str] = {
            "reason": reason,
            "cancelled_at": locked.cancel_requested_at.isoformat(),
        }
        if note:
            entry["note"] = note
        locked.metadata = {
            **locked.metadata,
            "cancellations": [
                *locked.metadata.get("cancellations", []),
                entry,
            ],
        }
        locked.save(
            update_fields=[
                "parcel_id",
                "cancel_requested_at",
                "parcel_state",
                "metadata",
                "updated_at",
            ]
        )

    @classmethod
    def _cancel_at_boxnow_in_flight(
        cls, metadata: dict
    ) -> tuple[str, float] | None:
        """A ``minted_after_cancel`` parcel whose cancel may still be running.

        ``(parcel id, seconds since it was recorded)`` for an entry with
        no outcome yet (``canceled_at_boxnow`` or ``cancel_error``, which
        :meth:`_cancel_parcel_minted_after_cancel` writes after its call)
        recorded less than ``_MINT_CLAIM_TTL_SECONDS`` ago. That bound is
        far beyond one cancel call with its retries, so an older entry
        with no outcome is from a worker that stopped: no cancel is
        running, and the lookup after a P410 reads what became of it.
        """
        for entry in metadata.get("minted_after_cancel", []):
            if "canceled_at_boxnow" in entry or "cancel_error" in entry:
                continue
            age = cls._seconds_since(entry.get("minted_at"))
            if age is not None and age < cls._MINT_CLAIM_TTL_SECONDS:
                return str(entry.get("parcel_id")), age
        return None

    @classmethod
    def reset_shipment_for_reissue(cls, shipment: BoxNowShipment) -> None:
        """Clear a CANCELED shipment's parcel so a fresh one can be created.

        A cancelled parcel keeps its ``delivery_request_id`` and
        ``parcel_id``, and :meth:`create_shipment_for_order` returns the
        existing shipment as soon as it sees a delivery request, so a
        cancelled-before-pickup order could never be re-shipped (the same
        dead end ``AcsService.reset_shipment_for_remint`` removes). If
        BoxNow still answers the new request with P410 (duplicate order
        number), the creation task raises its usual alert.

        The old identifiers move to ``metadata['previous_parcels']``; the
        state returns to ``PENDING_CREATION`` and the normal creation path
        issues the new parcel. Refuses unless the parcel is CANCELED, and
        while a parcel created after the cancel is still being cancelled at
        BoxNow (:meth:`_cancel_at_boxnow_in_flight`).
        """
        with transaction.atomic():
            locked = BoxNowShipment.objects.select_for_update().get(
                pk=shipment.pk
            )
            if locked.parcel_state != BoxNowParcelState.CANCELED:
                raise BoxNowAPIError(
                    409,
                    message=(
                        "Only a CANCELED parcel can be reissued "
                        f"(shipment={locked.pk} is {locked.parcel_state})."
                    ),
                )

            metadata = dict(locked.metadata or {})
            if pending := cls._cancel_at_boxnow_in_flight(metadata):
                parcel_id, age = pending
                # Its creation would answer P410 and take over that very
                # parcel, which the running cancel then cancels.
                raise BoxNowBusyError(
                    409,
                    message=(
                        f"BoxNow parcel {parcel_id}, created after shipment "
                        f"{locked.pk} was canceled, is being canceled at "
                        f"BoxNow right now (created {age:.1f}s ago). "
                        "Reissue once that is done."
                    ),
                )
            if locked.has_parcel:
                metadata.setdefault("previous_parcels", []).append(
                    {
                        "delivery_request_id": locked.delivery_request_id,
                        "parcel_id": locked.parcel_id,
                        "cancelled_at": (
                            locked.cancel_requested_at.isoformat()
                            if locked.cancel_requested_at
                            else None
                        ),
                    }
                )
            metadata.pop("mint_started_at", None)
            # A cancel that read the row before this reset must not write
            # its result over it (see ``_cancel_unrecorded_parcel``).
            metadata["reset_for_reissue_at"] = timezone.now().isoformat()

            previous = locked.parcel_id
            locked.delivery_request_id = None
            locked.parcel_id = None
            locked.parcel_state = BoxNowParcelState.PENDING_CREATION
            locked.cancel_requested_at = None
            locked.label_url = ""
            locked.metadata = metadata
            locked._change_reason = "Reset for reissue via admin"
            locked.save(
                update_fields=[
                    "delivery_request_id",
                    "parcel_id",
                    "parcel_state",
                    "cancel_requested_at",
                    "label_url",
                    "metadata",
                    "updated_at",
                ]
            )
            logger.info(
                "reset_shipment_for_reissue: shipment=%s (order=%s) reset to "
                "PENDING_CREATION; previous parcel %s archived to "
                "metadata.previous_parcels",
                locked.pk,
                locked.order_id,
                previous,
            )

    # ------------------------------------------------------------------
    # apply_webhook_event
    # ------------------------------------------------------------------

    @classmethod
    def apply_webhook_event(cls, envelope: dict) -> BoxNowParcelEvent | None:
        """
        Process a verified BoxNow CloudEvents webhook envelope.

        Why this method is not itself decorated with @transaction.atomic
        ----------------------------------------------------------------
        The outer idempotency check (``BoxNowParcelEvent`` already exists)
        must be visible to all DB connections before we enter the inner
        atomic block.  Wrapping everything in a single outer transaction
        would cause the idempotency SELECT to read uncommitted state from
        a concurrent call in the same outer transaction.  Instead the
        inner ``transaction.atomic()`` context manager handles
        consistency for the state-changing work only.

        Idempotency
        -----------
        ``webhook_message_id`` maps to the CloudEvents ``id`` field and
        is a unique DB column.  If a record for that ID already exists
        we return ``None`` immediately — BoxNow will receive a 200 OK so
        it stops retrying.

        Out-of-order delivery
        ---------------------
        BoxNow's retry mechanism can deliver events out of chronological
        order.  We only update ``shipment.parcel_state`` when the event's
        ``event_time`` is newer than ``shipment.last_event_at``, so a
        late-arriving ``in-depot`` event never overwrites an already
        applied ``delivered`` state.

        Args:
            envelope: The full parsed webhook JSON body.

        Returns:
            The created ``BoxNowParcelEvent``, or ``None`` if the event
            was already processed (idempotent no-op).
        """
        data: dict = envelope["data"]
        message_id: str = envelope["id"]
        # SHA-256 of the HMAC-signed ``data`` bytes, stamped by the webhook
        # view. Absent only for events queued before this field shipped;
        # "" rather than None so the stored column has one spelling for
        # "no fingerprint" — every use below already tests it for truth.
        data_fingerprint: str = envelope.get("_data_fingerprint") or ""

        # --- Replay window -------------------------------------------------
        # ``data.time`` is inside the HMAC-signed bytes, so an old event
        # cannot be re-dated. The dedup rows below are kept for
        # ``CARRIER_TRACKING_EVENT_RETENTION_DAYS``, far longer than this
        # window (``settings`` refuses the reverse), so every event the
        # window admits still meets its own row, and one it refuses never
        # needed the row.
        signed_time = parse_datetime(data["time"])
        max_age = timedelta(days=settings.BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS)
        if signed_time is not None and signed_time < timezone.now() - max_age:
            logger.warning(
                "apply_webhook_event: event older than %s days — ignoring "
                "(message_id=%s, time=%s)",
                settings.BOXNOW_WEBHOOK_MAX_EVENT_AGE_DAYS,
                message_id,
                data["time"],
            )
            return None

        # --- Idempotency check (outside transaction) ----------------------
        # Dedup on the message id (BoxNow retries reuse it) AND on the
        # signed-content fingerprint (a replay under a forged/new id keeps
        # the same signed ``data``, so it collides here even though the id
        # differs).
        from django.db.models import Q

        dedup = Q(webhook_message_id=message_id)
        if data_fingerprint:
            dedup |= Q(data_fingerprint=data_fingerprint)
        if BoxNowParcelEvent.objects.filter(dedup).exists():
            logger.info(
                "apply_webhook_event: already processed — skipping "
                "(message_id=%s, data_fingerprint=%s)",
                message_id,
                (data_fingerprint or "<none>")[:12],
            )
            return None

        # --- Pre-check shipment exists (no lock — autocommit) ----------
        parcel_id: str = data["parcelId"]
        if not BoxNowShipment.objects.filter(parcel_id=parcel_id).exists():
            # BoxNow may fire hooks before we have finished persisting
            # the shipment row (race between create_shipment_for_order
            # task and the first incoming hook).  Log and return — the
            # webhook view will still return 200 OK.
            logger.warning(
                "apply_webhook_event: no BoxNowShipment found for "
                "parcel_id=%s (message_id=%s) — ignoring",
                parcel_id,
                message_id,
            )
            return None

        # --- Map webhook event to our enum -------------------------------
        # `event_type` is a CharField so it accepts either an enum
        # member's `.value` (the canonical case) or the raw webhook
        # string when BoxNow ships a state we haven't mapped yet —
        # narrow to `str` either way and store that.
        raw_event: str = data["event"]
        mapped_state: str
        try:
            mapped_state = BoxNowParcelState.from_webhook_event(raw_event)
        except ValueError:
            logger.warning(
                "apply_webhook_event: unknown BoxNow event %r for "
                "parcel_id=%s — storing as-is and continuing",
                raw_event,
                parcel_id,
            )
            mapped_state = raw_event

        # --- Parse event timestamp ---------------------------------------
        event_time = signed_time

        # --- Atomic block: lock shipment + create event + update order ---
        # ``select_for_update`` MUST live inside ``transaction.atomic``
        # — outside, under autocommit, the lock is released the instant
        # the SELECT statement completes (silent no-op). The previous
        # code took the lock outside the block and then read the stale
        # ``shipment`` reference inside, leaving the state-update path
        # racy under two concurrent webhooks for the same parcel.
        with transaction.atomic():
            try:
                shipment: BoxNowShipment = lock_with_order(
                    BoxNowShipment.objects.filter(parcel_id=parcel_id)
                )
            except BoxNowShipment.DoesNotExist:
                # Disappeared between the pre-check and the lock — same
                # outcome: skip and let BoxNow retry the webhook.
                logger.warning(
                    "apply_webhook_event: BoxNowShipment for parcel_id=%s "
                    "vanished between pre-check and lock (message_id=%s)",
                    parcel_id,
                    message_id,
                )
                return None

            # Re-check idempotency inside the lock. The ``select_for_update``
            # on the shipment above serialises concurrent webhooks for THIS
            # parcel, so a racing duplicate blocks here and then sees the
            # row. A replay under a fresh id carries a matching
            # ``data_fingerprint`` but a NEW ``message_id`` — which the
            # message_id-keyed ``get_or_create`` below would not catch — so
            # guard the fingerprint explicitly.
            if (
                data_fingerprint
                and BoxNowParcelEvent.objects.filter(
                    data_fingerprint=data_fingerprint
                ).exists()
            ):
                logger.warning(
                    "apply_webhook_event: replay detected — "
                    "data_fingerprint=%s already processed under a "
                    "different message_id (incoming id=%s) — skipping",
                    data_fingerprint[:12],
                    message_id,
                )
                return None

            # Re-check idempotency inside the transaction in case a
            # concurrent request inserted the row after our outer check.
            event, created = BoxNowParcelEvent.objects.get_or_create(
                webhook_message_id=message_id,
                defaults={
                    "shipment": shipment,
                    "data_fingerprint": data_fingerprint,
                    "event_type": mapped_state,
                    "parcel_state": data.get("parcelState", ""),
                    "event_time": event_time,
                    "display_name": (
                        data.get("eventLocation", {}).get("displayName", "")
                    ),
                    "postal_code": (
                        data.get("eventLocation", {}).get("postalCode", "")
                    ),
                    "additional_information": data.get(
                        "additionalInformation", ""
                    ),
                    "raw_payload": envelope,
                },
            )

            if not created:
                # Race: another worker beat us here between the outer
                # check and the get_or_create call.
                logger.info(
                    "apply_webhook_event: message_id=%s inserted by "
                    "concurrent worker — no-op",
                    message_id,
                )
                return None

            # --- Update shipment state (out-of-order protection) ---------
            if shipment.last_event_at is None or (
                event_time is not None and event_time > shipment.last_event_at
            ):
                shipment.parcel_state = mapped_state
                shipment.last_event_at = event_time
                shipment.save(
                    update_fields=[
                        "parcel_state",
                        "last_event_at",
                        "updated_at",
                    ]
                )
                logger.info(
                    "apply_webhook_event: parcel_id=%s state → %s "
                    "(event_time=%s)",
                    parcel_id,
                    mapped_state,
                    event_time,
                )
            else:
                logger.info(
                    "apply_webhook_event: parcel_id=%s out-of-order "
                    "event %r (event_time=%s ≤ last_event_at=%s) — "
                    "shipment state NOT updated",
                    parcel_id,
                    raw_event,
                    event_time,
                    shipment.last_event_at,
                )

            # --- Map BoxNow event to Order status transition --------------
            cls._apply_order_status_transition(shipment, mapped_state)

            # --- Enqueue arrival notification for final-destination -------
            # Wrap ``.delay`` in ``transaction.on_commit`` so the Celery
            # worker only sees the BoxNowParcelEvent row AFTER this
            # atomic block commits. Without the wrapper the worker can
            # dequeue before commit and crash on ``DoesNotExist`` (same
            # class of bug as ACS order 47 — see project memory
            # ``project_shipping_dispatch_on_commit``).
            if mapped_state == BoxNowParcelState.FINAL_DESTINATION:
                from shipping_boxnow.tasks import (
                    boxnow_send_arrival_notification,
                )
                from tenant.celery import dispatch_on_commit

                # Deferred to on_commit — we're inside ``transaction.atomic``
                # and Celery dispatched mid-transaction can deliver to a
                # worker that races the COMMIT, causing
                # ``BoxNowParcelEvent.DoesNotExist``. The schema is stamped
                # at registration for the same reason it is everywhere
                # else: this webhook loops over tenants, so by the time the
                # hook fires the connection may be on another one.
                dispatch_on_commit(boxnow_send_arrival_notification, [event.id])

            # --- Inline WebSocket notification on parcel delivery ---------
            # No email here — the customer already gets order-status emails
            # from the order app. This single Notification row + its post-save
            # signal fan-out is enough for the BOXNOW_PARCEL_DELIVERED toast
            # the Nuxt websocket plugin wires up.
            elif mapped_state == BoxNowParcelState.DELIVERED:
                cls._dispatch_delivered_notification(shipment)

        return event

    # ------------------------------------------------------------------
    # _dispatch_delivered_notification (private helper)
    # ------------------------------------------------------------------

    @staticmethod
    def _dispatch_delivered_notification(shipment: BoxNowShipment) -> None:
        """Create a BOXNOW_PARCEL_DELIVERED in-app notification.

        Fast-path inline dispatch (no Celery task) since this only writes
        a single row and the post-save signal handles the WebSocket fan-out.
        Failures are logged but never propagate — the webhook signature was
        already verified, so we always want to return 200 to BoxNow.
        """
        order = shipment.order
        if not order.user_id:
            # Guest order — no in-app notification target.
            return

        try:
            from notification.enum import (
                NotificationCategoryEnum,
                NotificationKindEnum,
                NotificationPriorityEnum,
                NotificationTypeEnum,
            )
            from notification.services import (
                create_user_notification,
            )
            from order.storefront_links import account_order_path

            translations = {
                "el": {
                    "title": "Το πακέτο παραλήφθηκε",
                    "message": (
                        "Παραλάβατε το πακέτο σας από το BOX NOW locker"
                    ),
                },
            }
            create_user_notification(
                user=order.user,
                translations=translations,
                kind=NotificationKindEnum.SUCCESS,
                category=NotificationCategoryEnum.SHIPPING,
                priority=NotificationPriorityEnum.NORMAL,
                notification_type=NotificationTypeEnum.BOXNOW_PARCEL_DELIVERED,
                link=account_order_path(order),
            )
        except Exception:
            logger.exception(
                "BoxNow delivered notification failed for order %s "
                "(parcel=%s) — webhook still returns 200",
                order.id,
                shipment.parcel_id,
            )

    # ------------------------------------------------------------------
    # sync_shipment_state — REST poll fallback (defence-in-depth)
    # ------------------------------------------------------------------

    # Synthetic message-id prefix for events recorded via the REST poll
    # path instead of a CloudEvents webhook delivery. Stays compatible
    # with the unique-key idempotency contract on
    # ``BoxNowParcelEvent.webhook_message_id`` while making the source
    # of each row traceable in audits.
    _POLL_MESSAGE_ID_PREFIX = "poll"

    @classmethod
    def sync_shipment_state(cls, shipment: BoxNowShipment) -> dict[str, Any]:
        """Reconcile one shipment with the BoxNow REST API.

        Why this exists
        ---------------
        BoxNow's webhook URL is **partner-managed on BoxNow's side**
        (per Webhook-Based Parcel Tracking Guide v1.4 §"Hook
        Management": _"BOX NOW will assist partners in configuring
        their webhook to the appropriate URL"_). There is no
        self-serve registration. If their support hasn't wired our
        URL yet — or a single delivery is silently dropped — the
        webhook path goes dark and parcel state freezes at whatever
        we last observed (e.g. ``new`` after creation). A 15-minute
        poll converges state independent of webhook health.

        How it stays consistent with the webhook path
        ---------------------------------------------
        * Each event row inserted carries a deterministic synthetic
          ``webhook_message_id`` of the form
          ``poll:{parcel_id}:{event_type}:{event_time_iso}``. The
          unique constraint on the column means a re-poll of the
          same parcel is idempotent — duplicates collapse silently.
        * Before inserting we also check for an event matching
          ``(shipment, event_type, event_time)`` so that a real
          webhook event that landed first (with BoxNow's own message
          id) is never duplicated by the poll.
        * State updates honour the same out-of-order protection as
          ``apply_webhook_event``: ``shipment.parcel_state`` only
          moves forward when the new event's ``event_time`` is
          strictly greater than ``shipment.last_event_at``.
        * Downstream side-effects mirror the webhook path: order
          status cascades via ``_apply_order_status_transition``,
          locker-arrival notification on
          ``final-destination``, delivered notification on
          ``delivered``.

        Returns:
            ``{"parcel_id", "events_synced", "state", "last_event_at"}``
        """
        if not shipment.parcel_id:
            logger.warning(
                "sync_shipment_state: shipment %s has no parcel_id — "
                "cannot poll",
                shipment.pk,
            )
            return {
                "parcel_id": None,
                "events_synced": 0,
                "state": shipment.parcel_state,
                "last_event_at": shipment.last_event_at,
            }

        parcel_id = shipment.parcel_id
        logger.info(
            "sync_shipment_state: polling BoxNow for parcel_id=%s",
            parcel_id,
        )

        # ``paymentMode`` has "Default value: prepaid" (API Manual v7.2,
        # §6.5.3; partner-api-1.68.yaml, ``PaymentMode``), which would
        # filter a cash-on-delivery parcel out of a call naming none, so
        # the parcel is asked for in the mode it was created with (#691).
        response = BoxNowClient().get_parcel_info(
            parcel_id=parcel_id, payment_mode=shipment.payment_mode
        )
        data_rows: list[dict] = (response or {}).get("data") or []
        if not data_rows:
            logger.warning(
                "sync_shipment_state: BoxNow returned no data for "
                "parcel_id=%s — likely not yet visible or wrong id",
                parcel_id,
            )
            # Still bump last_polled_at so the batch task can move on
            # to next candidates rather than spinning on this one.
            BoxNowShipment.objects.filter(pk=shipment.pk).update(
                last_polled_at=timezone.now()
            )
            return {
                "parcel_id": parcel_id,
                "events_synced": 0,
                "state": shipment.parcel_state,
                "last_event_at": shipment.last_event_at,
            }

        parcel = data_rows[0]
        events: list[dict] = parcel.get("events") or []
        events_synced = 0

        # Apply events in chronological order so the state machine
        # observes transitions the same way the webhook stream would
        # have delivered them (oldest first).
        for event in sorted(events, key=lambda e: e.get("createTime") or ""):
            applied = cls._apply_poll_event(shipment, parcel, event)
            if applied is not None:
                events_synced += 1

        BoxNowShipment.objects.filter(pk=shipment.pk).update(
            last_polled_at=timezone.now()
        )
        shipment.refresh_from_db(
            fields=["parcel_state", "last_event_at", "last_polled_at"]
        )

        logger.info(
            "sync_shipment_state: parcel_id=%s events_synced=%d state=%s",
            parcel_id,
            events_synced,
            shipment.parcel_state,
        )

        return {
            "parcel_id": parcel_id,
            "events_synced": events_synced,
            "state": shipment.parcel_state,
            "last_event_at": shipment.last_event_at,
        }

    @classmethod
    def _apply_poll_event(
        cls,
        shipment: BoxNowShipment,
        parcel: dict,
        event: dict,
    ) -> BoxNowParcelEvent | None:
        """Idempotently insert one poll-derived event and cascade state.

        Returns the new ``BoxNowParcelEvent`` row, or ``None`` if the
        event was already recorded (via webhook or a prior poll).
        """
        raw_event = event.get("type") or ""
        event_time_raw = event.get("createTime")
        if not raw_event or not event_time_raw:
            logger.warning(
                "_apply_poll_event: malformed event for parcel_id=%s — %r",
                shipment.parcel_id,
                event,
            )
            return None

        try:
            mapped_state = BoxNowParcelState.from_webhook_event(raw_event)
        except ValueError:
            logger.warning(
                "_apply_poll_event: unknown BoxNow event %r for "
                "parcel_id=%s — recording as-is",
                raw_event,
                shipment.parcel_id,
            )
            mapped_state = raw_event

        event_time = parse_datetime(event_time_raw)

        with transaction.atomic():
            locked = lock_with_order(
                BoxNowShipment.objects.filter(pk=shipment.pk)
            )

            # Two-stage dedup so the poll never duplicates a webhook
            # row that arrived with BoxNow's own CloudEvents id.
            already_recorded = BoxNowParcelEvent.objects.filter(
                shipment=locked,
                event_type=mapped_state,
                event_time=event_time,
            ).exists()
            if already_recorded:
                return None

            synthetic_id = (
                f"{cls._POLL_MESSAGE_ID_PREFIX}:{locked.parcel_id}:"
                f"{mapped_state}:{event_time_raw}"
            )

            new_event, created = BoxNowParcelEvent.objects.get_or_create(
                webhook_message_id=synthetic_id,
                defaults={
                    "shipment": locked,
                    "event_type": mapped_state,
                    "parcel_state": parcel.get("state", ""),
                    "event_time": event_time,
                    "display_name": event.get("locationDisplayName", "") or "",
                    "postal_code": event.get("postalCode", "") or "",
                    "additional_information": "",
                    "raw_payload": {
                        "source": "poll",
                        "event": event,
                        "parcel_summary": {
                            "id": parcel.get("id"),
                            "state": parcel.get("state"),
                            "updateTime": parcel.get("updateTime"),
                        },
                    },
                },
            )

            if not created:
                # Lost a race with a concurrent poll that won the
                # unique-key insert microseconds earlier.
                return None

            if locked.last_event_at is None or (
                event_time is not None and event_time > locked.last_event_at
            ):
                locked.parcel_state = mapped_state
                locked.last_event_at = event_time
                locked.save(
                    update_fields=[
                        "parcel_state",
                        "last_event_at",
                        "updated_at",
                    ]
                )

            cls._apply_order_status_transition(locked, mapped_state)

            if mapped_state == BoxNowParcelState.FINAL_DESTINATION:
                from shipping_boxnow.tasks import (
                    boxnow_send_arrival_notification,
                )
                from tenant.celery import dispatch_on_commit

                dispatch_on_commit(
                    boxnow_send_arrival_notification, [new_event.id]
                )
            elif mapped_state == BoxNowParcelState.DELIVERED:
                cls._dispatch_delivered_notification(locked)

        return new_event

    # ------------------------------------------------------------------
    # sync_lockers
    # ------------------------------------------------------------------

    @classmethod
    def sync_lockers(cls) -> dict[str, int]:
        """
        Fetch all BoxNow APM lockers from the API and upsert them into
        the local ``BoxNowLocker`` table.

        Designed to be called by the ``sync_boxnow_lockers`` Celery beat
        task on a daily schedule.  Returns a summary dict so the task
        can log the outcome.

        Strategy
        --------
        We collect all ``external_id`` values returned by BoxNow and
        process them in batches of 100 inside their own ``atomic``
        blocks.  After all batches are done, any locker whose
        ``external_id`` is absent from the API response for
        ``BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION`` syncs in a row
        is marked ``is_active=False``; a list that is empty or smaller
        than ``BOXNOW_LOCKER_SYNC_MIN_FRACTION`` of the active lockers
        changes no counter and deactivates nothing.

        Returns:
            ``{"created": N, "updated": M, "deactivated": K,
            "skipped_no_country": S}``
        """
        started = time.monotonic()
        client = BoxNowClient()
        # The partner id IS the account identity: a catalogue fetched
        # under one partner is meaningless to another. Staging spent an
        # afternoon failing every voucher with "invalid locker" because
        # its table held production's lockers while its credentials
        # pointed at a different partner, and nothing in the logs said
        # so. Always state whose catalogue this is.
        logger.info(
            "sync_lockers: fetching APM destinations for partner=%s",
            client.partner_id,
            extra={"boxnow_partner_id": client.partner_id},
        )
        destinations: list[dict] = client.list_destinations(location_type="apm")
        known_before = BoxNowLocker.objects.count()
        logger.info(
            "sync_lockers: BoxNow returned %d destinations for partner=%s "
            "in %.2fs (we currently hold %d) — sample ids: %s",
            len(destinations),
            client.partner_id,
            time.monotonic() - started,
            known_before,
            # Enough to eyeball against a failing shipment's locker id.
            [str(d.get("id", "")) for d in destinations[:5]],
            extra={
                "boxnow_partner_id": client.partner_id,
                "boxnow_destinations": len(destinations),
                "boxnow_known_before": known_before,
            },
        )

        # The baseline of the guard below, taken before the upserts: the
        # lockers this response adds must not raise the bar it is held to.
        active_before = BoxNowLocker.objects.filter(is_active=True).count()
        seen_external_ids: set[str] = set()
        created_count = 0
        updated_count = 0
        skipped_no_country = 0
        batch_size = 100

        for batch_start in range(0, len(destinations), batch_size):
            batch = destinations[batch_start : batch_start + batch_size]
            with writing_lockers():
                for dest in batch:
                    external_id: str = str(dest.get("id", ""))
                    if not external_id:
                        logger.warning(
                            "sync_lockers: destination with no id — "
                            "skipping: %r",
                            dest,
                        )
                        continue

                    # A destination we cannot place on a map is not a
                    # destination. BoxNow's stage catalogue serves one
                    # locker whose coordinates lost their decimal point
                    # (lat "96065874308606"), and the column is
                    # Decimal(10, 7) — so the INSERT raised
                    # NumericValueOutOfRange, the batch rolled back and
                    # the whole catalogue sync died on one bad row.
                    # Staging therefore kept serving production's locker
                    # ids and every voucher it minted came back P402
                    # "invalid locker".
                    if not _has_usable_coordinates(dest):
                        logger.warning(
                            "sync_lockers: destination %s has coordinates "
                            "outside the world (lat=%r lng=%r) — skipping "
                            "it rather than failing the whole sync",
                            external_id,
                            dest.get("lat"),
                            dest.get("lng"),
                            extra={"boxnow_locker_external_id": external_id},
                        )
                        continue

                    # A rate belongs to a country's zone: a locker we
                    # can't place in a country can't be checked against
                    # the destination's rates, and
                    # defaulting to GR used to let a Cypriot locker with
                    # dropped country data mint as if it were Greek.
                    # Skipped rather than deactivated — added to
                    # ``seen_external_ids`` so an existing row keeps its
                    # last-known-good country until BoxNow sends one
                    # again, instead of being marked inactive because
                    # one sync response glitched.
                    if not (dest.get("country") or "").strip():
                        skipped_no_country += 1
                        seen_external_ids.add(external_id)
                        logger.warning(
                            "sync_lockers: destination %s has no country — "
                            "skipping it rather than defaulting to GR",
                            external_id,
                            extra={"boxnow_locker_external_id": external_id},
                        )
                        continue

                    seen_external_ids.add(external_id)

                    _locker, was_created = (
                        BoxNowLocker.objects.update_or_create(
                            external_id=external_id,
                            defaults=cls._locker_defaults_from_dest(dest),
                        )
                    )
                    if was_created:
                        created_count += 1
                    else:
                        updated_count += 1

        # --- Withdraw lockers the partner stopped returning ----------------
        # The partner list churns about 3% a day, so one absence withdraws
        # nothing: an active locker it did not return counts an absence, and
        # is deactivated at BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION
        # in a row. A returned locker was reset and reactivated above.
        deactivated_count = 0
        too_small = (
            len(seen_external_ids)
            < active_before * settings.BOXNOW_LOCKER_SYNC_MIN_FRACTION
        )
        if not seen_external_ids or too_small:
            # An empty or far smaller list is an error response, not a
            # withdrawal of the rest: nothing moves, the counters included,
            # so a bad answer cannot count towards a deactivation.
            logger.error(
                "sync_lockers: partner=%s returned %d destinations for %d "
                "active lockers (minimum fraction %s) — no locker "
                "deactivated and no absence counted",
                client.partner_id,
                len(seen_external_ids),
                active_before,
                settings.BOXNOW_LOCKER_SYNC_MIN_FRACTION,
                extra={
                    "boxnow_partner_id": client.partner_id,
                    "boxnow_destinations": len(seen_external_ids),
                    "boxnow_active": active_before,
                },
            )
        else:
            with writing_lockers():
                absent = BoxNowLocker.objects.filter(is_active=True).exclude(
                    external_id__in=seen_external_ids
                )
                absent_count = absent.update(
                    consecutive_absent_syncs=F("consecutive_absent_syncs") + 1
                )
                deactivated_count = BoxNowLocker.objects.filter(
                    is_active=True,
                    consecutive_absent_syncs__gte=(
                        settings.BOXNOW_LOCKER_ABSENT_SYNCS_BEFORE_DEACTIVATION
                    ),
                ).update(is_active=False)
            if deactivated_count:
                # ``update`` sends no ``post_save``: the cached locker
                # list would keep serving the withdrawn lockers.
                mark_model_stale(BoxNowLocker)
            # Wholesale absence means this catalogue belongs to a
            # DIFFERENT partner than the rows we already had — the exact
            # shape of a credentials/data mismatch, and the reason every
            # subsequent voucher would fail with "invalid locker".
            if known_before and absent_count > known_before / 2:
                logger.warning(
                    "sync_lockers: partner=%s did not return %d of %d "
                    "existing lockers — the local catalogue likely belongs "
                    "to a different BoxNow account. Vouchers minted "
                    "against the old ids will be rejected as invalid "
                    "lockers.",
                    client.partner_id,
                    absent_count,
                    known_before,
                    extra={
                        "boxnow_partner_id": client.partner_id,
                        "boxnow_absent": absent_count,
                        "boxnow_known_before": known_before,
                    },
                )

        # A locker created or reactivated here has no sizes until the
        # catalogue names it: the store's last catalogue may already, so
        # the order a resync runs for is not refused until the next run.
        from shipping_boxnow.catalogue import apply_remembered_catalogues

        try:
            apply_remembered_catalogues()
        except LockWaitRanOut:
            # The absences above are committed: a task retry would run
            # the sync again and count them twice. The hourly catalogue
            # run sizes the new lockers instead.
            logger.warning(
                "sync_lockers: partner=%s — another locker writer held the "
                "lock past the timeout; the next catalogue run sizes the "
                "new lockers",
                client.partner_id,
                extra={"boxnow_partner_id": client.partner_id},
            )

        logger.info(
            "sync_lockers: partner=%s created=%d updated=%d deactivated=%d "
            "skipped_no_country=%d active=%d in %.2fs",
            client.partner_id,
            created_count,
            updated_count,
            deactivated_count,
            skipped_no_country,
            BoxNowLocker.objects.filter(is_active=True).count(),
            time.monotonic() - started,
            extra={
                "boxnow_partner_id": client.partner_id,
                "boxnow_created": created_count,
                "boxnow_updated": updated_count,
                "boxnow_deactivated": deactivated_count,
                "boxnow_skipped_no_country": skipped_no_country,
            },
        )
        return {
            "created": created_count,
            "updated": updated_count,
            "deactivated": deactivated_count,
            "skipped_no_country": skipped_no_country,
        }

    # ------------------------------------------------------------------
    # fetch_label_bytes
    # ------------------------------------------------------------------

    @classmethod
    def fetch_label_bytes(cls, shipment: BoxNowShipment) -> bytes:
        """
        Return the PDF label bytes for a parcel, using the Django cache
        to avoid repeated downloads.

        Cache key: ``boxnow:label:{parcel_id}``
        TTL:       1 hour (labels don't change once printed).

        Args:
            shipment: The shipment whose label to fetch.

        Returns:
            Raw PDF bytes.

        Raises:
            BoxNowError: The shipment has no parcel id yet.
            BoxNowAPIError: The BoxNow API returned an error.
        """
        if not shipment.parcel_id:
            raise BoxNowError(
                "Cannot fetch a label before the parcel is created."
            )
        cache_key = f"boxnow:label:{shipment.parcel_id}"
        cached: bytes | None = cache.get(cache_key)
        if cached is not None:
            return cached

        logger.info(
            "fetch_label_bytes: cache miss for parcel_id=%s — "
            "fetching from BoxNow",
            shipment.parcel_id,
        )
        label_bytes: bytes = BoxNowClient().fetch_parcel_label(
            shipment.parcel_id
        )
        cache.set(cache_key, label_bytes, timeout=_LABEL_CACHE_TTL)
        return label_bytes

    @staticmethod
    def label_filename(shipment: BoxNowShipment) -> str:
        """The file name a parcel's voucher PDF is downloaded under."""
        return f"boxnow-voucher-{shipment.parcel_id}.pdf"

    @classmethod
    def fetch_labels_zip(
        cls, shipments: Iterable[BoxNowShipment]
    ) -> tuple[bytes, list[dict[str, Any]]]:
        """Bundle the voucher PDFs for ``shipments`` into one zip archive.

        One :meth:`fetch_label_bytes` call per parcel (each cached for an
        hour), stored under :meth:`label_filename`. A shipment with no
        ``parcel_id`` is left out: BoxNow has no voucher for it yet.

        A label that fails is collected and reported, never raised, so
        one bad parcel does not stop the others. Returns
        ``(zip_bytes, failures)``; ``zip_bytes`` is empty when no label
        was bundled.
        """
        buffer = io.BytesIO()
        bundled = 0
        failures: list[dict[str, Any]] = []

        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for shipment in shipments:
                if not shipment.parcel_id:
                    continue
                try:
                    pdf = cls.fetch_label_bytes(shipment)
                except Exception as exc:
                    logger.exception(
                        "fetch_labels_zip: parcel %s (order #%s) could not "
                        "be fetched — continuing with the rest",
                        shipment.parcel_id,
                        shipment.order_id,
                    )
                    failures.append(
                        {
                            "shipment_id": shipment.pk,
                            "order_id": shipment.order_id,
                            "parcel_id": shipment.parcel_id,
                            "error": str(exc),
                        }
                    )
                    continue
                archive.writestr(cls.label_filename(shipment), pdf)
                bundled += 1

        if not bundled:
            return b"", failures
        return buffer.getvalue(), failures

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @classmethod
    def _apply_order_status_transition(
        cls,
        shipment: BoxNowShipment,
        mapped_state: BoxNowParcelState | str,
    ) -> None:
        """
        Advance the Order's status based on the BoxNow parcel event.

        Uses ``OrderLifecycleService.update_order_status`` so signals and history
        logging fire correctly.  Swallows ``InvalidStatusTransitionError``
        with a warning so that an out-of-order or duplicate webhook event
        cannot roll back the already-recorded ``BoxNowParcelEvent``.

        A ``canceled`` parcel moves no order. BoxNow defines it as
        "Parcel has been canceled by the sender" (Webhook Tracking Guide
        v1.4.6, p. 2; API Manual v7.2, §6.5.3), and the sender is the
        store: a cancel of the order already ran ``cancel_order``, and a
        parcel canceled while the order is open was canceled on purpose
        (a wrong locker, a re-issue). The shipment is recorded CANCELED
        by the caller, and the open order behind it needs follow-up
        (``order.lifecycle.follow_up``) until staff re-issue the parcel or cancel
        the order.

        Safety rules:
        - Never move a terminal order (DELIVERED, COMPLETED, CANCELED,
          RETURNED, REFUNDED) backwards.
        - Only advance to SHIPPED if the order is still PENDING or
          PROCESSING.
        - Only advance to DELIVERED/RETURNED from non-terminal
          states (or states before the target).

        Args:
            shipment:     The ``BoxNowShipment`` whose parcel event fired
                          (must have ``order`` loaded/loadable).
            mapped_state: The ``BoxNowParcelState`` (or raw string for
                          unknown events).
        """
        # Lazy imports avoid circular dependencies at startup.
        from order.exceptions import InvalidStatusTransitionError
        from order.lifecycle.service import OrderLifecycleService

        order: Order = shipment.order
        current_status: str = order.status

        # Never touch a terminal order.
        if current_status in _TERMINAL_ORDER_STATUSES:
            logger.info(
                "_apply_order_status_transition: order=%s already in "
                "terminal state %r — skipping",
                order.id,
                current_status,
            )
            return

        new_status: str | None = None

        if mapped_state in _SHIPPED_EVENTS:
            # final-destination / accepted-to-locker → SHIPPED
            if current_status in _PRE_SHIPPED_STATUSES:
                new_status = "SHIPPED"

        elif mapped_state == BoxNowParcelState.DELIVERED:
            new_status = "DELIVERED"

        elif mapped_state in (
            BoxNowParcelState.RETURNED,
            BoxNowParcelState.EXPIRED,
            BoxNowParcelState.MISSING,
            BoxNowParcelState.LOST,
            BoxNowParcelState.ACCEPTED_FOR_RETURN,
        ):
            new_status = "RETURNED"

        elif mapped_state == BoxNowParcelState.CANCELED:
            # Never the order's status (see the docstring).
            logger.info(
                "BoxNow: parcel canceled for order=%s in status %r — the "
                "order is left as it is",
                order.id,
                current_status,
            )
            return

        # new / in-depot / pending-creation events → no order status change.

        if new_status is None or new_status == current_status:
            return

        # BoxNow can deliver a parcel between two polls / webhook
        # deliveries without us ever observing an intermediate
        # final_destination event (especially if the customer picks
        # up immediately). The order state machine requires
        # PROCESSING → SHIPPED → DELIVERED, so a direct jump is
        # rejected. Walk the missing SHIPPED step first. Mirrors
        # ``AcsService._apply_order_status_transition`` — same gap.
        #
        # RETURNED-family events (returned / expired / missing / lost /
        # accepted-for-return) share the gap: the parcel physically
        # left us before it could come back, but the SHIPPED-mapping
        # event may never have been observed (missed webhook, or the
        # jump happened between polls) — verified for the ACS twin
        # against prod orders 179 & 189 (2026-07). The SHIPPED hop is
        # silent on this path: "your order is on the way" moments
        # before "your order was returned" would mislead; the RETURNED
        # transition sends its own status-update email.
        if (
            new_status in ("DELIVERED", "RETURNED")
            and current_status in _PRE_SHIPPED_STATUSES
        ):
            try:
                OrderLifecycleService.update_order_status(
                    order,
                    "SHIPPED",
                    silent_for_customer=new_status == "RETURNED",
                )
            except InvalidStatusTransitionError as exc:
                logger.warning(
                    "BoxNow: cannot bridge order=%s through SHIPPED "
                    "before %s (%r → SHIPPED): %s",
                    order.id,
                    new_status,
                    current_status,
                    exc,
                )
                return
            logger.info(
                "BoxNow: bridged order=%s through SHIPPED "
                "(%r → SHIPPED → %r; parcel event %r arrived without an "
                "observed shipped-mapping event)",
                order.id,
                current_status,
                new_status,
                str(mapped_state),
            )

        logger.info(
            "_apply_order_status_transition: order=%s %r → %r "
            "(boxnow_event=%r)",
            order.id,
            current_status,
            new_status,
            mapped_state,
        )
        try:
            OrderLifecycleService.update_order_status(order, new_status)
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "_apply_order_status_transition: invalid transition for "
                "order=%s (%r → %r): %s — ignoring",
                order.id,
                current_status,
                new_status,
                exc,
            )
            return

        # BoxNow COD is paid at the locker: the customer must pay at
        # the APM terminal before the compartment opens, so a parcel
        # can only reach ``delivered`` after the money was collected.
        # (Unlike ACS, where the courier remits later and the nightly
        # COD reconcile confirms the payout — BoxNow's API has no
        # payout endpoint, and none is needed.)
        #
        # Then mirror AcsService: auto-complete paid orders when the
        # carrier hands them DELIVERED. ``silent_for_customer=True``
        # because the customer just got the DELIVERED notifications in
        # this same transition.
        if new_status == "DELIVERED":
            if shipment.payment_mode == BoxNowPaymentMode.COD:
                cls._mark_cod_order_paid_on_delivery(shipment)
            OrderLifecycleService.maybe_advance_to_completed(
                order, silent_for_customer=True
            )

    @classmethod
    def _mark_cod_order_paid_on_delivery(cls, shipment: BoxNowShipment) -> None:
        """Flip a COD order's payment from PENDING to COMPLETED.

        BoxNow collects COD at the locker terminal *before* the
        compartment opens, so a ``delivered`` parcel event is proof of
        payment — no later remittance-reconcile step exists (or is
        offered by the BoxNow API). Mirrors
        ``AcsService._mark_cod_order_paid_if_pending``: idempotent on
        ``payment_status == PENDING`` and fires ``order_paid`` so the
        Meta CAPI Purchase dispatch runs (COD orders are past the
        PENDING → PROCESSING transition that normally emits it).
        """
        from order.payments.service import PaymentSettlementService
        from order.signals import order_paid

        order = shipment.order
        # The status flip and the ledger row are one atomic step under the
        # order lock (``settle_cod_payment``); ``order_paid`` is only sent
        # by the call that settled it.
        if not PaymentSettlementService.settle_cod_payment(
            order,
            amount=shipment.amount_to_be_collected,
            provider=_COD_PAYMENT_METHOD,
            reference=shipment.parcel_id,
        ):
            return
        logger.info(
            "BoxNow COD delivered: order=%s payment_status PENDING -> "
            "COMPLETED (parcel=%s)",
            order.id,
            shipment.parcel_id,
        )
        order_paid.send(sender=type(order), order=order)

    @classmethod
    def _advance_pending_order_to_processing(cls, order: Order) -> None:
        """Bump a PENDING order to PROCESSING after voucher mint.

        See AcsService._advance_pending_order_to_processing for the
        rationale — same UX guarantee for COD shoppers on the BoxNow
        path.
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
                "BoxNow voucher mint: could not advance order=%s PENDING -> "
                "PROCESSING: %s",
                order.id,
                exc,
            )

    @staticmethod
    def _locker_defaults_from_dest(dest: dict) -> dict:
        """
        Build the ``defaults`` dict for ``BoxNowLocker.update_or_create``
        from a raw BoxNow destination object.

        BoxNow field names use camelCase; we map them to our snake_case
        columns here so ``sync_lockers`` stays readable.
        """
        from shipping_boxnow.enum import BoxNowLockerType

        raw_type = dest.get("locationType", "apm")
        try:
            locker_type = BoxNowLockerType(raw_type)
        except ValueError:
            locker_type = BoxNowLockerType.APM

        # BoxNow returns the address fields at the **top level** of the
        # destination object (``addressLine1`` / ``postalCode`` /
        # ``country``), not nested under an ``address`` sub-object. The
        # previous version of this method walked a non-existent
        # ``dest["address"]`` dict, so every synced locker landed in
        # the DB with empty address fields — silently breaking
        # postal-code filtering and the admin display.
        return {
            "type": locker_type,
            # "" not NULL — see the model. The serializer is what turns
            # a blank into the null the API contract publishes.
            "image_url": dest.get("imageUrl") or "",
            "lat": dest.get("lat", 0),
            "lng": dest.get("lng", 0),
            "title": dest.get("title", ""),
            "name": dest.get("name", ""),
            "address_line_1": dest.get("addressLine1", ""),
            "address_line_2": dest.get("addressLine2", ""),
            "postal_code": dest.get("postalCode", ""),
            "country_code": (dest.get("country") or "").strip().upper(),
            "note": dest.get("note", ""),
            "is_active": True,
            "consecutive_absent_syncs": 0,
            "last_synced_at": timezone.now(),
        }
