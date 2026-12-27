"""What an ACS shipment's state does to its order's status."""

from __future__ import annotations

from order.enum.status import (
    NOT_SHIPPED_STATUSES,
    STATUSES_NO_REPORT_MOVES,
    OrderStatus,
)
from order.lifecycle.cancel import OrderCancellation
from shipping.followed_parcel import order_follows
from shipping.parcel_reports import move_order
from shipping_acs.enum.shipment_state import AcsShipmentState
from shipping_acs.models import AcsShipment
from shipping_acs.services.common import SHIPPED_STATES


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
        if current_status in STATUSES_NO_REPORT_MOVES:
            return None

        new_status: OrderStatus | None = None
        if mapped_state in SHIPPED_STATES:
            if current_status in NOT_SHIPPED_STATUSES:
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
            and current_status in NOT_SHIPPED_STATUSES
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
            and current_status not in STATUSES_NO_REPORT_MOVES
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
