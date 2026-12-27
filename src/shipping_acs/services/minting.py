"""Asking ACS for an order's voucher."""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from order.models.history import OrderHistory
from order.models.order import Order
from shipping import alerts as shipping_alerts
from shipping.enum import ShippingKind
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
    VoucherNotRequestedError,
)
from shipping.locks import lock_with_order
from shipping.services import DELIVERY_NOTES_MAX_LEN
from shipping.voucher_requests import (
    drop_parcel_here,
    may_request,
    why_not_requested,
    without_parcel_here,
)
from shipping_acs import client as acs_client
from shipping_acs import config as acs_config
from shipping_acs import voucher_hold
from shipping_acs.attention import needs_no_voucher, voucher_request_unknown
from shipping_acs.enum.charge_type import AcsChargeType
from shipping_acs.enum.cod_payment_way import AcsCodPaymentWay
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsError,
    AcsRetryableError,
    AcsUndocumentedHttpError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestNotSentError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.models.unrecognised_voucher import (
    AcsUnrecognisedVoucherResolution,
    AcsUnrecognisedVoucherSource,
)
from shipping_acs.services.common import (
    audit_envelope,
    delivery_notes,
    kg_from_grams,
    normalize_phone_for_acs,
    recipient_name,
    stale_claim_message,
    voucher_pickup_date,
    zipcode_for_acs,
)
from shipping_acs.services.mint_claims import AcsMintClaims
from shipping_acs.services.order_status import AcsOrderStatus
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from tenant.credentials import tenant_site_name

logger = logging.getLogger(__name__)


class AcsVoucherMinting:
    """Asking ACS for an order's voucher."""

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

            # The order the caller read before this lock can predate an
            # edit that committed while it waited. Everything below (the
            # request, its audit record, the claim) uses the locked one.
            order = shipment.order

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

            # Nor for an order whose parcel goes some other way: the
            # voucher's number would take the place of the one its customer
            # follows. A request that may have reached ACS is no new one: it
            # is settled below, as for any order.
            why_not = (
                None
                if AcsMintClaims.request_is_open(shipment)
                or may_request(shipment)
                else why_not_requested(order)
            )
            if ships_nothing or awaits_payment or why_not:
                stale_claim, hold = "", None
                AcsMintClaims._voucher_request_no_longer_held(
                    shipment,
                    "Held voucher request: order ships nothing"
                    if ships_nothing
                    else "Held voucher request: order awaits payment"
                    if awaits_payment
                    else "Held voucher request: none is requested",
                )
                if why_not:
                    drop_parcel_here(shipment)
            else:
                # Only an order that is sent needs the store's ACS
                # credentials (``AcsConfigError``): one that ships nothing,
                # awaits payment or goes another way is refused above
                # whatever they are.
                # Nothing is written before this, so a failure leaves no
                # claim.
                client = acs_client.AcsClient()
                # A voucher request whose answer was lost: ACS may hold a
                # voucher for this order, and ``ACS_Create_Voucher`` has no
                # idempotency key, so nothing sends another one until staff
                # resolve it (``adopt_voucher`` / ``request_voucher_again``).
                if voucher_request_unknown(shipment):
                    assert shipment.voucher_request_unknown_at is not None
                    raise AcsVoucherRequestUnknownError(
                        f"The voucher request for order {order.id} has an "
                        "unknown outcome since "
                        f"{shipment.voucher_request_unknown_at.isoformat()}: "
                        "check ACS before requesting again."
                    )

                metadata = shipment.metadata or {}
                claim_age = AcsMintClaims._expired_claim_age(order, metadata)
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
                        AcsMintClaims._MINT_CLAIM_TTL_SECONDS,
                        extra={
                            "order_id": order.id,
                            "shipment_pk": shipment.pk,
                            "carrier": "acs",
                            "phase": "phase1_stale_claim",
                            "claim_age_seconds": claim_age,
                        },
                    )
                    stale_claim = stale_claim_message(claim_age)
                    hold = None
                    AcsMintClaims._set_voucher_request_unknown(shipment)
                else:
                    stale_claim = ""
                    # ACS is failing: this request waits, with no claim to
                    # expire into the unknown state.
                    hold = voucher_hold.holding()
                    if hold is None:
                        AcsMintClaims._claim_mint(order, shipment, metadata)
                    else:
                        AcsMintClaims._mark_voucher_request_held(shipment)

        if ships_nothing:
            raise ShipmentNotNeededError(order.id)
        if awaits_payment:
            raise ShipmentAwaitingPaymentError(order.id)
        if why_not:
            raise VoucherNotRequestedError(order.id, why=why_not)
        if stale_claim:
            AcsMintClaims._alert_voucher_request_unknown(order.id, stale_claim)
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
        request_id = AcsMintClaims._request_id(shipment, our_claim)

        # ----- Phase 2: API call (no DB lock held) -----
        try:
            params = cls._build_create_voucher_params(order, shipment, client)
            audit_request = audit_envelope(params, order)
        except Exception as exc:
            # Nothing was sent. Refused locally (an invalid postcode) or
            # failed building the request: record it where the admin
            # reads ACS's own rejections, and release the claim so
            # "Issue ACS voucher now" works the moment the order is fixed.
            # It no longer waits for ACS either: sent again unchanged it
            # would fail the same way on every sweep.
            cls._record_last_error(shipment, {}, exc)
            AcsMintClaims._release_mint_claim(shipment, our_claim, held=False)
            raise
        try:
            result = client.create_voucher(params, request_id=request_id)
        except AcsVoucherRequestNotSentError as exc:
            # Stopped at its slot: the hold began while this request
            # waited for it (stamp it as held), or the hold could not be
            # read (Celery retries). The client sent nothing either way,
            # so there is no ACS error to record.
            AcsMintClaims._release_mint_claim(
                shipment,
                our_claim,
                held=True
                if isinstance(exc, AcsVoucherRequestHeldError)
                else None,
            )
            raise
        except Exception as exc:
            cls._record_last_error(shipment, params, exc)
            if not AcsMintClaims._outcome_is_known(exc):
                AcsMintClaims._voucher_request_lost(
                    order, shipment, exc, our_claim
                )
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
            AcsMintClaims._release_mint_claim(shipment, our_claim, held=held)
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
                AcsMintClaims._voucher_request_lost(
                    order, shipment, api_error, our_claim
                )
            voucher_hold.record_refusal(request_id)
            AcsMintClaims._release_mint_claim(shipment, our_claim, held=False)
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
            order_deleted = shipment.order.is_deleted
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
                cls._record_unused_voucher(shipment, voucher_no)
                shipment.save(update_fields=["metadata"])
                unused_answer = True

            elif order_deleted:
                # Nobody needs it, and its page is gone (#1484): the shipment
                # is retired and the voucher deleted at ACS like any other of
                # ours that no shipment uses.
                logger.warning(
                    "Order %s was deleted while ACS issued voucher %s — "
                    "deleting it at ACS.",
                    order.id,
                    voucher_no,
                    extra={
                        "order_id": order.id,
                        "shipment_pk": shipment.pk,
                        "carrier": "acs",
                        "voucher_no": voucher_no,
                        "phase": "phase3_order_deleted",
                    },
                )
                cls._record_unused_voucher(shipment, voucher_no)
                shipment.metadata = without_parcel_here(shipment.metadata)
                shipment.metadata.pop("mint_started_at", None)
                shipment.metadata.pop("unknown_request", None)
                shipment.shipment_state = AcsShipmentState.CANCELED
                shipment.voucher_request_unknown_at = None
                shipment.voucher_request_held_at = None
                shipment._change_reason = "Order deleted while ACS answered"
                shipment.save(
                    update_fields=[
                        "shipment_state",
                        "voucher_request_unknown_at",
                        "voucher_request_held_at",
                        "metadata",
                        "updated_at",
                    ]
                )
                unused_answer = True

            else:
                metadata = without_parcel_here(shipment.metadata)
                metadata.pop("mint_started_at", None)
                metadata.pop("unknown_request", None)
                # Clear any stale ``last_error`` from a prior failed
                # attempt so ops looking at the row don't mistake an old
                # error for the current state. Mirrors BoxNow's success
                # path which already nulls ``last_error`` (see
                # src/shipping_boxnow/services/creation.py).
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
                AcsUnrecognisedVouchers._settle_unrecognised_vouchers(
                    [voucher_no, *children],
                    AcsUnrecognisedVoucherResolution.ADOPTED,
                    shipment=shipment,
                )

        if unused_answer:
            shipment = cls._delete_unused_voucher(
                client, shipment, voucher_no, voucher_pickup_date(params)
            )
            if order_deleted:
                raise ShipmentNotNeededError(order.id)
            return shipment

        if late_answer:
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
        AcsOrderStatus._advance_pending_order_to_processing(order)
        return shipment

    @staticmethod
    def _record_unused_voucher(shipment: AcsShipment, voucher_no: str) -> None:
        """Put *voucher_no* on *shipment*, which the caller locks and saves,
        as one no shipment uses.

        Before ACS is asked to delete it, and the delete runs after the
        transaction commits (#640): no staff action waits on the row for an
        ACS call, and no outcome of the delete (a refusal, a lost answer, a
        crash) can lose the number. :meth:`_delete_unused_voucher` takes it
        off once ACS confirms.
        """
        metadata = shipment.metadata or {}
        orphans = list(metadata.get("orphan_vouchers") or [])
        orphans.append(voucher_no)
        metadata["orphan_vouchers"] = orphans
        shipment.metadata = metadata

    @classmethod
    def _delete_unused_voucher(
        cls,
        client: acs_client.AcsClient,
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
        never forgotten either way. Of a deleted order, staff are emailed its
        number too: the order has no page left to say it.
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
                AcsUnrecognisedVouchers._keep_unrecognised_vouchers(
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
            if shipment.order.is_deleted:
                shipping_alerts.alert_admins_voucher_not_canceled(
                    order_id=shipment.order_id,
                    carrier="ACS",
                    number=voucher_no,
                    error=str(exc),
                    remedy=_(
                        "Delete it from “ACS vouchers matching no order” or in "
                        "the ACS portal. Until then ACS can charge it."
                    ),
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
        AcsUnrecognisedVouchers._settle_unrecognised_vouchers(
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

    @classmethod
    def _build_create_voucher_params(
        cls,
        order: Order,
        shipment: AcsShipment,
        client: acs_client.AcsClient,
    ) -> dict[str, Any]:
        """Translate Order + AcsShipment fields to the ACS payload."""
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
            "Recipient_Name": recipient_name(order),
            "Recipient_Address": order.street,
            "Recipient_Address_Number": order.street_number,
            "Recipient_Zipcode": zipcode_for_acs(order, country_code),
            "Recipient_Region": order.city,
            "Recipient_Phone": normalize_phone_for_acs(order.phone),
            "Recipient_Cell_Phone": normalize_phone_for_acs(order.phone),
            "Recipient_Country": country_code,
            "Recipient_Email": order.email or "",
            "Charge_Type": shipment.charge_type,
            "Item_Quantity": shipment.item_quantity,
            "Weight": kg_from_grams(shipment.weight_grams),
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
            "Delivery_Notes": delivery_notes(order).sent,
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
