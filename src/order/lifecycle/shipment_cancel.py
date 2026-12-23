"""The courier's side of an order cancel: asking it to cancel the voucher,
and recording what it answers, or that it has not answered yet.

No transaction is open while a courier answers: a customer cancel asks
before the order row is locked, a staff or system cancel after its commit
(``order.lifecycle.cancel``), and an answer is written under the order's row
lock in a short transaction of its own.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from order.enum.status import (
    OrderStatus,
)
from order.exceptions import (
    CourierUnreachableError,
    ParcelWithCourierError,
)
from order.models.history import OrderHistory
from order.models.order import (
    Order,
)
from order.signals import (
    order_shipment_cancel_answered,
)
from shipping.exceptions import (
    CarrierBusyError,
    CarrierError,
    CarrierUnavailableError,
)
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

# ``metadata['cancellation']['shipment_cancel']`` of an order canceled
# because its shipment already was: the courier was not asked, and the
# shipment is canceled. The same shape ``cancel_attached_shipment`` writes.
SHIPMENT_ALREADY_CANCELED: dict[str, Any] = {
    "attempted": False,
    "dispatched": True,
}

# ``metadata['shipment_cancel_pending']`` of an order a staff or system
# cancel committed and whose courier has not answered yet. It is written
# with the cancel, in its transaction, and removed together with the
# courier's answer (``cancel_attached_shipment``), which is asked for only
# after that commit. A worker that stops in between leaves the flag, and
# ``order.tasks.finish_pending_shipment_cancels`` asks the courier then.
SHIPMENT_CANCEL_PENDING_FLAG = "shipment_cancel_pending"

# ``metadata['shipment_cancel_unanswered']`` of a pending cancel whose
# courier gave no answer (``CarrierUnavailableError``): ``since`` (the
# first such attempt), ``attempts`` and ``last_error``. It stays beside
# :data:`SHIPMENT_CANCEL_PENDING_FLAG` while the sweep asks again, for
# ``ORDER_SHIPMENT_CANCEL_RETRY_HOURS`` after the cancel, and goes with it
# once an answer is recorded.
SHIPMENT_CANCEL_UNANSWERED_KEY = "shipment_cancel_unanswered"


def shipment_cancel_retry_until(canceled_at: datetime | None) -> datetime:
    """When the courier of a pending shipment cancel made at *canceled_at*
    (the order's ``status_updated_at``) stops being asked again after
    giving no answer."""
    return (canceled_at or timezone.now()) + timedelta(
        hours=settings.ORDER_SHIPMENT_CANCEL_RETRY_HOURS
    )


def shipment_cancel_wait_minutes() -> int:
    """The longest a canceled order left with
    :data:`SHIPMENT_CANCEL_PENDING_FLAG` waits before
    ``finish_pending_shipment_cancels`` asks its courier: the age the
    sweep takes a cancel at, plus the time between two of its runs."""
    return (
        math.ceil(settings.ORDER_SHIPMENT_CANCEL_SWEEP_AFTER_SECONDS / 60)
        + settings.ORDER_SHIPMENT_CANCEL_SWEEP_EVERY_MINUTES
    )


class ShipmentCancellation:
    @classmethod
    def _note_shipment_canceled_without_order(cls, order: Order) -> None:
        """Tell staff the order's shipment was canceled but the order was not.

        The shipment is canceled (at the courier, or only locally when no
        voucher had been issued) before the order row is locked, so the
        order cancel can still fail afterwards: most likely the order
        moved on while the courier answered (staff marking it shipped; a
        courier that accepts the cancel has not collected the parcel),
        and any other failure of the locked cancel ends the same way.
        The order then stays live with no voucher behind it. Nothing
        reverses a shipment cancel, so staff must create a new voucher;
        the ERROR line raises the logged-errors alert and the note is
        where staff read about the order. The note states only what is
        known (the shipment is canceled, the order is not, and its
        current status), never why. An order another request canceled
        in the meantime needs neither.
        """

        current_status = Order.objects.values_list("status", flat=True).get(
            pk=order.pk
        )
        if current_status == OrderStatus.CANCELED:
            return
        logger.error(
            "Order %s: a customer cancel canceled its shipment, but the "
            "order (status %s) was not canceled; it needs a new voucher",
            order.id,
            current_status,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                "The customer asked to cancel this order and its "
                "shipment was canceled, but the order itself was not "
                f"canceled (its status is {current_status}). The shipment "
                "no longer has a voucher: create a new one if the order "
                "is still to ship."
            ),
        )

    @classmethod
    def _ask_courier_to_cancel(
        cls, order: Order, reason: str
    ) -> dict[str, Any] | None:
        """Cancel the order's voucher at the courier before the order moves.

        Returns the ``shipment_cancel`` outcome to record on the order
        (the same shape :meth:`cancel_attached_shipment` writes), or
        ``None`` when the order's status no longer allows a cancel — the
        courier is not asked about an order that will not cancel, and
        the locked re-check in :meth:`OrderCancellation._cancel_order_locked` raises the
        usual status error. Raises :class:`ParcelWithCourierError` when
        the courier refuses and :class:`CourierUnreachableError` when it
        gives no answer (``CarrierUnavailableError``). Only courier
        errors are the courier's answer: anything else is a fault of
        ours and propagates as itself.

        Runs before the order row is locked, outside any transaction of
        its own: the carrier calls are three-phase so they never hold a
        transaction open across the courier's HTTP round trip
        (``idle_in_transaction_session_timeout`` would kill it), and the
        order row stays unlocked while the courier answers. The locked
        re-check afterwards is what decides the order's fate
        (:meth:`_note_shipment_canceled_without_order` covers a
        shipment canceled for an order that then did not cancel).
        """

        current = Order.objects.get(pk=order.pk)
        if not current.can_be_canceled:
            return None

        try:
            dispatched = ShippingService.cancel_shipment(current, reason=reason)
        except CarrierUnavailableError as exc:
            logger.warning(
                "Customer cancel of order %s stopped: the courier gave no "
                "answer to the voucher cancel: %s",
                order.id,
                exc,
                exc_info=True,
            )
            raise CourierUnreachableError(
                order_id=order.id,
                reason=str(
                    _(
                        "We could not reach the courier to cancel your "
                        "parcel. Please try again in a few minutes."
                    )
                ),
            ) from exc
        except CarrierError as exc:
            logger.warning(
                "Customer cancel of order %s refused: the courier refused "
                "the voucher cancel: %s",
                order.id,
                exc,
                exc_info=True,
            )
            raise ParcelWithCourierError(
                order_id=order.id,
                reason=str(
                    _(
                        "Your parcel is already with the courier, so the "
                        "order can no longer be canceled. Contact the store "
                        "to arrange a return."
                    )
                ),
            ) from exc
        return {"attempted": True, "dispatched": dispatched}

    @classmethod
    def cancel_attached_shipment(cls, order: Order, reason: str) -> bool:
        """Best-effort: cancel the courier voucher of a canceled order.

        The staff / system half of :meth:`OrderCancellation.cancel_order`, the only path
        that cancels an order, so every cancel reaches the carrier. A
        customer cancel asks the courier first
        (:meth:`_ask_courier_to_cancel`) and is refused when the courier
        refuses.

        **Runs with no transaction open**, after the cancel committed:
        ``cancel_order`` registers it with ``transaction.on_commit``, and
        ``order.tasks.finish_pending_shipment_cancels`` runs it for an
        order whose worker stopped before it got here
        (:data:`SHIPMENT_CANCEL_PENDING_FLAG`). The carrier cancels are
        three-phase (lock, release, call, lock again), which only holds
        when nothing around them keeps a transaction open: called inside
        the cancel's own, every row that cancel locked stayed locked
        across the courier's HTTP round trip, and the shipment was
        locked after the order (#713, #613).

        Routed through ``ShippingService.cancel_shipment`` so each
        carrier enforces its own cancellability rules. Common
        rejections (ACS voucher already in a pickup list, BoxNow
        parcel already accepted at a locker) are recorded on
        ``order.metadata['cancellation']['shipment_cancel']`` so the
        admin can see why the cascade didn't reach the courier and
        coordinate the in-transit return out of band. A refusal is also
        left as a staff-only ``OrderHistory`` note. *order* gets the
        metadata as it was written.

        **"Already running" is not an answer.** A
        ``CarrierBusyError`` is our own refusal: another cancel of this
        voucher holds its claim (the sweep beside a first attempt still
        waiting for the courier, two runs of the sweep), or a creation
        is in flight or still settling. Nothing was asked of the
        courier, so nothing is recorded and the flag stays: the call
        that is running records what the courier says, or the sweep
        asks again once the claim is gone. Recording it would keep "a
        cancel is already in progress" as the courier's answer, with a
        staff note, while that other cancel succeeds.

        **No answer is not an answer either, for a while.** A
        ``CarrierUnavailableError`` (the courier unreachable, timed out,
        failing on its side, refusing our credentials) says nothing about
        the parcel. Until ``ORDER_SHIPMENT_CANCEL_RETRY_HOURS`` after the
        cancel the flag stays, the attempt is counted in
        :data:`SHIPMENT_CANCEL_UNANSWERED_KEY`, staff get one history note
        saying the parcel is still live (a courier that is down for us
        may still collect it) and that the courier is being asked again,
        and the sweep asks on each run. After that the last failure is recorded as the answer,
        with the usual note, and the parcel is staff's. A courier's
        refusal is recorded at once: asking again gets the same answer.

        Returns True when the courier gave no answer, whether the cancel
        is left for the sweep to ask again or its retries are over; False
        otherwise. The sweep asks that courier about no other order in
        its run either way.

        Never raises — the order is canceled whatever the courier, or
        the write of its answer, does. An answer that could not be
        written leaves the flag, so the sweep asks again; both carriers'
        cancel is a no-op on a shipment already canceled.
        """

        # A customer cancel asked the courier before the order moved and
        # recorded the answer: the courier is not asked a second time.
        # With no flag there is nothing to do; a flag beside an answer
        # (a writer that put back a copy loaded before the answer) is
        # removed below, or the sweep would take the order on every run.
        metadata = order.metadata or {}
        answered = "shipment_cancel" in (metadata.get("cancellation") or {})
        if answered and SHIPMENT_CANCEL_PENDING_FLAG not in metadata:
            return False

        info: dict[str, Any] | None = None
        no_answer = False
        if not answered:
            logger.info(
                "Cascading order cancel to carrier voucher | order=%s "
                "reason=%r",
                order.id,
                reason,
            )
            try:
                dispatched = ShippingService.cancel_shipment(
                    order, reason=reason
                )
                info = {
                    "attempted": True,
                    "dispatched": dispatched,
                }
            except CarrierBusyError as exc:
                logger.info(
                    "Order %s canceled; its shipment is already being "
                    "worked on, so the courier was not asked and the "
                    "cancel stays pending: %s",
                    order.id,
                    exc,
                )
                return False
            except CarrierUnavailableError as exc:
                if timezone.now() < shipment_cancel_retry_until(
                    order.status_updated_at
                ):
                    cls._note_unanswered_shipment_cancel(order, exc)
                    return True
                no_answer = True
                info = {
                    "attempted": True,
                    "dispatched": False,
                    "error": str(exc),
                }
                logger.warning(
                    "Order %s canceled, and its courier gave no answer to "
                    "the voucher cancel for %s hours; staff take it over: "
                    "%s",
                    order.id,
                    settings.ORDER_SHIPMENT_CANCEL_RETRY_HOURS,
                    exc,
                    exc_info=True,
                )
            except Exception as exc:  # pragma: no cover - logged below
                info = {
                    "attempted": True,
                    "dispatched": False,
                    "error": str(exc),
                }
                logger.warning(
                    "Order %s canceled, but courier voucher cancel failed: %s",
                    order.id,
                    exc,
                    exc_info=True,
                )

        try:
            recorded = cls._record_shipment_cancel(order, info)
            if recorded and info is not None and "error" in info:
                # The carrier outcome belongs where staff read about the
                # order, not only in a metadata blob: the order is
                # canceled (and refunded) while the parcel may still be
                # delivered.

                OrderHistory.log_note(
                    order=order,
                    note=(
                        "Order canceled, but the courier did not cancel "
                        f"the parcel: {info['error']}. The parcel may "
                        "still be delivered; arrange its return with the "
                        "courier."
                    ),
                )
        except Exception:
            logger.exception(
                "Order %s is canceled, but the courier's answer to the "
                "shipment cancel (%s) could not be recorded; the "
                "pending-cancel sweep asks again",
                order.id,
                info,
            )
        return no_answer

    @classmethod
    def _note_unanswered_shipment_cancel(
        cls, order: Order, exc: CarrierUnavailableError
    ) -> None:
        """Count an attempt at a pending shipment cancel that the courier
        gave no answer to, and tell staff the first time.

        Written under the order's row lock, merged into the metadata as it
        is then (as :meth:`_record_shipment_cancel`), and only while the
        cancel is still pending with no answer: a run that recorded an
        answer meanwhile wins. *order* gets the metadata as written.
        Never raises: the count is for staff, and the sweep asks again
        with or without it.
        """
        try:
            with transaction.atomic():
                metadata: dict[str, Any] = (
                    Order.objects.select_for_update()
                    .filter(pk=order.pk)
                    .values_list("metadata", flat=True)
                    .get()
                ) or {}
                answered = "shipment_cancel" in (
                    metadata.get("cancellation") or {}
                )
                if answered or SHIPMENT_CANCEL_PENDING_FLAG not in metadata:
                    order.metadata = metadata
                    return
                previous = metadata.get(SHIPMENT_CANCEL_UNANSWERED_KEY) or {}
                attempts = int(previous.get("attempts", 0)) + 1
                metadata[SHIPMENT_CANCEL_UNANSWERED_KEY] = {
                    "since": previous.get("since")
                    or timezone.now().isoformat(),
                    "attempts": attempts,
                    "last_error": str(exc),
                }
                Order.objects.filter(pk=order.pk).update(metadata=metadata)
                order.metadata = metadata
                logger.warning(
                    "Order %s canceled, but its courier gave no answer to "
                    "the voucher cancel (attempt %s); asking again until "
                    "%s: %s",
                    order.id,
                    attempts,
                    shipment_cancel_retry_until(
                        order.status_updated_at
                    ).isoformat(),
                    exc,
                )
                if attempts == 1:
                    every = settings.ORDER_SHIPMENT_CANCEL_SWEEP_EVERY_MINUTES
                    hours = settings.ORDER_SHIPMENT_CANCEL_RETRY_HOURS
                    OrderHistory.log_note(
                        order=order,
                        note=(
                            "Order canceled, but the courier gave no "
                            f"answer to the parcel cancel: {exc}. The "
                            "parcel is still live and can be picked up "
                            "meanwhile: call the courier if it must not "
                            "ship. The cancel is also asked again "
                            f"automatically every {every} minutes for up "
                            f"to {hours} hours; a note follows here if it "
                            "never answers."
                        ),
                    )
        except Exception:
            logger.exception(
                "Order %s is canceled and its courier gave no answer to "
                "the shipment cancel (%s); the attempt could not be "
                "counted, and the pending-cancel sweep asks again",
                order.id,
                exc,
            )

    @staticmethod
    def _record_shipment_cancel(
        order: Order, info: dict[str, Any] | None
    ) -> bool:
        """Write the courier's answer on the order row as it is now.

        No lock was held while the courier answered, so the order may
        have changed: the metadata is read again under the row lock and
        the answer merged into it, never written from the copy the
        caller loaded. Returns False, and keeps what is there, when an
        answer is already recorded (another run got here first), and
        when there is none to record (*info* is ``None``).

        The pending flag, and the count of unanswered attempts beside it,
        go in the same write, and only when the row then holds an answer:
        a row with a flag and no answer is still to be asked about.

        ``.update(...)`` writes the one column that changed and runs no
        ``post_save`` receiver.
        """
        with transaction.atomic():
            metadata: dict[str, Any] = (
                Order.objects.select_for_update()
                .filter(pk=order.pk)
                .values_list("metadata", flat=True)
                .get()
            ) or {}
            answered = "shipment_cancel" in (metadata.get("cancellation") or {})
            recorded = info is not None and not answered
            if recorded:
                metadata.setdefault("cancellation", {})["shipment_cancel"] = (
                    info
                )
            stale_flag = answered and SHIPMENT_CANCEL_PENDING_FLAG in metadata
            if recorded or stale_flag:
                metadata.pop(SHIPMENT_CANCEL_PENDING_FLAG, None)
                metadata.pop(SHIPMENT_CANCEL_UNANSWERED_KEY, None)
                Order.objects.filter(pk=order.pk).update(metadata=metadata)
        order.metadata = metadata
        if recorded:
            # Once the answer is written: nothing a receiver does can undo it.
            order_shipment_cancel_answered.send(sender=Order, order=order)
        return recorded
