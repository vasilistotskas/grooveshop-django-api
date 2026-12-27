"""What an ACS shipment's state does to its order's status."""

from __future__ import annotations

import logging

from order.enum.status import OrderStatus
from order.exceptions import InvalidStatusTransitionError
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from shipping.parcel_reports import move_order, order_follows
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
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
        mapped_state: str, current_status: str
    ) -> OrderStatus | None:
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

        new_status: OrderStatus | None = None
        if mapped_state in SHIPPED_STATES:
            if current_status in PRE_SHIPPED_ORDER_STATUSES:
                new_status = OrderStatus.SHIPPED
        elif mapped_state == AcsShipmentState.DELIVERED:
            new_status = OrderStatus.DELIVERED
        elif mapped_state in (
            AcsShipmentState.RETURNED,
            AcsShipmentState.LOST,
        ):
            new_status = OrderStatus.RETURNED
        elif (
            mapped_state == AcsShipmentState.CANCELED
            and current_status in PRE_SHIPPED_ORDER_STATUSES
        ):
            new_status = OrderStatus.CANCELED

        if new_status == current_status:
            return None
        return new_status

    @classmethod
    def voucher_retired_on_shipped_order(
        cls, mapped_state: str, current_status: str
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
        shipment: AcsShipment,
        *,
        silent_for_customer: bool = False,
    ) -> None:
        """Do to the order of *shipment*, locked with it by the caller, what
        the shipment's state means for it (``shipping.parcel_reports``).

        ``silent_for_customer`` exists for REPLAYS, where the carrier
        event is historic and the customer has long since moved on:
        emailing "your order was returned" about a July parcel in
        September is worse than saying nothing. The live poll leaves it
        ``False``.
        """
        order = shipment.order
        new_status = cls.order_status_for_shipment_state(
            shipment.shipment_state, order.status
        )
        if new_status == OrderStatus.CANCELED and order_follows(shipment):
            # Never produced by ACS tracking: the admin retire action or
            # a voucher cancel, i.e. a parcel that never left (the
            # mapping returns it only for an order not yet shipped).
            OrderCancellation.cancel_for_dead_shipment(
                order, carrier="ACS", silent_for_customer=silent_for_customer
            )
            return
        move_order(
            shipment, new_status, silent_for_customer=silent_for_customer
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

        Status is read with a fresh single-column query: the caller's
        order may be older than the row.
        """
        current_status = (
            Order.objects.filter(pk=order.pk)
            .values_list("status", flat=True)
            .first()
        )
        if current_status != "PENDING":
            return
        try:
            OrderLifecycleService.update_order_status(order, "PROCESSING")
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "ACS voucher mint: could not advance order=%s PENDING -> "
                "PROCESSING: %s",
                order.id,
                exc,
            )
