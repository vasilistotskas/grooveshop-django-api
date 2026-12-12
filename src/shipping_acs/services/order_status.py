"""What an ACS shipment's state does to its order's status."""

from __future__ import annotations

import logging

from order.exceptions import InvalidStatusTransitionError
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.services.common import (
    PRE_SHIPPED_ORDER_STATUSES,
    SHIPPED_STATES,
    TERMINAL_ORDER_STATUSES,
)

logger = logging.getLogger(__name__)


class AcsOrderStatus:
    """What a shipment's state means for its order's status, and the
    transitions it drives."""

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
        if mapped_state in SHIPPED_STATES:
            if current_status in PRE_SHIPPED_ORDER_STATUSES:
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
            and current_status in PRE_SHIPPED_ORDER_STATUSES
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

        Mirrors ``BoxNowTracking._apply_order_status_transition`` —
        same rules, different vocabulary.

        ``silent_for_customer`` exists for REPLAYS, where the carrier
        event is historic and the customer has long since moved on:
        emailing "your order was returned" about a July parcel in
        September is worse than saying nothing. The live poll leaves it
        ``False`` and behaves exactly as before.
        """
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
            and current_status in PRE_SHIPPED_ORDER_STATUSES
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
        # AcsCod._mark_cod_order_paid_if_pending).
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
        current_status = (
            Order.objects.filter(pk=order.pk)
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
