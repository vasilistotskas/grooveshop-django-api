"""Cancelling a BoxNow parcel and resetting a shipment for a new one."""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from order.models.history import OrderHistory
from order.models.order import Order
from shipping_boxnow import client as boxnow_client
from shipping_boxnow.enum import (
    BoxNowParcelState,
)
from shipping_boxnow.exceptions import (
    BoxNowAPIError,
    BoxNowAuthError,
    BoxNowBusyError,
    BoxNowCancelRefusedError,
    BoxNowRetryableError,
    BoxNowUnresolvedParcelError,
)
from shipping_boxnow.models import (
    BoxNowShipment,
)
from shipping_boxnow.services.claims import BoxNowMintClaims
from shipping_boxnow.services.common import (
    CANCELED_ORDER_STATUS,
    boxnow_order_number,
    creation_attempted,
)
from shipping_boxnow.services.parcels import BoxNowParcels, ListedParcel

logger = logging.getLogger(__name__)


class BoxNowCancellation:
    """Cancelling a BoxNow parcel and resetting a shipment for a new one."""

    @classmethod
    def _cancel_for_a_canceled_order(
        cls, order: Order
    ) -> BoxNowShipment | None:
        """Finish the cancel of a canceled order's shipment instead of
        creating its parcel.

        A staff or system order cancel goes on when the courier step is
        refused (``ShipmentCancellation.cancel_attached_shipment`` never raises):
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
            or shipment.order.status != CANCELED_ORDER_STATUS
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
                BoxNowMintClaims._hand_to_staff(shipment.pk)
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
    def _note_shipment_canceled_for_a_refund(order: Order) -> None:
        """Tell staff the BOX NOW shipment of an order still PROCESSING was
        canceled because its payment was refunded in full: a refund that
        fails or is reversed makes the order payable again, and nothing
        creates its parcel then but staff."""
        OrderHistory.log_note(
            order=order,
            note=(
                "The BOX NOW shipment was canceled because the order's "
                "payment was refunded in full. If the refund fails or is "
                "reversed and the order is to ship, press “Create BoxNow "
                "parcel now” on its BOX NOW shipment."
            ),
        )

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
        creation was never sent (:func:`creation_attempted`). One that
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
                if not creation_attempted(locked.metadata or {}):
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
                    age := BoxNowMintClaims._creation_in_flight(locked.metadata)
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
        boxnow_client.BoxNowClient().cancel_parcel(parcel_id)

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
            live = BoxNowParcels._live_parcels_at_boxnow(order_id)
        except BoxNowAPIError as exc:
            logger.warning(
                "cancel_shipment: shipment=%s has no parcel_id, its creation "
                "was sent, and BoxNow could not be asked about orderNumber "
                "%s: %s",
                shipment.pk,
                boxnow_order_number(order_id),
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
            case [ListedParcel(found, BoxNowParcelState.NEW)]:
                # A parcel whose cancel was only requested is cancelled
                # again: "Canceling a canceled parcel has no effect"
                # (§3.7), and a refusal stops the local cancel.
                pass
            case [ListedParcel(other, state)]:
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
            boxnow_client.BoxNowClient().cancel_parcel(found)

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
                age = BoxNowMintClaims._creation_in_flight(locked.metadata)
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
                unsettled = BoxNowMintClaims._creation_unsettled(
                    locked.metadata
                )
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
        """Mark a row CANCELED and log the cancellation; the caller locks.

        A mint claim older than the TTL (a worker that stopped) is cleared:
        a canceled shipment is never created for (``create_shipment_for_order``
        returns it unchanged) and no sweep reads it, so nothing else would.
        The key stays, set to None, as everywhere a claim ends
        (``creation_attempted`` reads that it was there). A claim still
        inside the TTL is a creation in flight, which its phase 3 settles.
        """
        cancelled_at = timezone.now()
        locked.cancel_requested_at = cancelled_at
        locked.parcel_state = BoxNowParcelState.CANCELED
        entry: dict[str, str] = {
            "reason": reason,
            "cancelled_at": cancelled_at.isoformat(),
        }
        if note:
            entry["note"] = note
        metadata = {**locked.metadata}
        if BoxNowMintClaims._claim_expired(metadata):
            metadata["mint_started_at"] = None
        metadata["cancellations"] = [
            *metadata.get("cancellations", []),
            entry,
        ]
        locked.metadata = metadata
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
        :meth:`_cancel_parcel_minted_after_cancel` writes after its call, or
        staff's ``staff_resolved_at``)
        recorded less than ``_MINT_CLAIM_TTL_SECONDS`` ago. That bound is
        far beyond one cancel call with its retries, so an older entry
        with no outcome is from a worker that stopped: no cancel is
        running, and the lookup after a P410 reads what became of it.
        """
        for entry in metadata.get("minted_after_cancel", []):
            if (age := BoxNowMintClaims.cancel_in_flight(entry)) is not None:
                return str(entry.get("parcel_id")), age
        return None

    @classmethod
    def reset_shipment_for_reissue(cls, shipment: BoxNowShipment) -> None:
        """Clear a CANCELED shipment's parcel so a fresh one can be created.

        A cancelled parcel keeps its ``delivery_request_id`` and
        ``parcel_id``, and :meth:`create_shipment_for_order` returns the
        existing shipment as soon as it sees a delivery request, so a
        cancelled-before-pickup order could never be re-shipped (the same
        dead end ``AcsVoucherRepairs.reset_shipment_for_remint`` removes). If
        BoxNow still answers the new request with P410 (duplicate order
        number), the creation task raises its usual alert.

        The old identifiers move to ``metadata['previous_parcels']``; the
        state returns to ``PENDING_CREATION`` and the normal creation path
        issues the new parcel. Refuses unless the parcel is CANCELED, and
        while a parcel created after the cancel is still being cancelled at
        BoxNow (:meth:`_cancel_at_boxnow_in_flight`), and while a parcel BoxNow
        may still hold is unresolved
        (``BoxNowMintClaims.holds_an_unresolved_parcel``), judged here on the
        locked row.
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
            # Judged on the locked row: a parcel recorded since the caller
            # looked (a cancel that failed meanwhile) is seen here.
            if BoxNowMintClaims.holds_an_unresolved_parcel(metadata):
                raise BoxNowUnresolvedParcelError(
                    f"BoxNow may still hold a parcel for shipment "
                    f"{locked.pk} that was created after its cancel or "
                    "beside another: check with BOX NOW and release the "
                    "order's delivery lock first."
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
