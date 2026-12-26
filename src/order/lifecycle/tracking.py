"""Tracking: a courier's tracking number lands on an order.

``add_tracking_info`` records it and advances the order to SHIPPED
(``advance_to_shipped``, which also ships an order that has no number). It
reads the order under its row lock and decides from that row: a caller's
copy can be stale (a carrier sync may have shipped the order since). The
number of a canceled voucher of the order is refused
(``CanceledVoucherNumberError``).
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.utils.translation import gettext_lazy as _

from order.enum.status import OrderStatus
from order.exceptions import (
    CanceledVoucherNumberError,
    InvalidStatusTransitionError,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

#: What whoever typed the number of a canceled voucher is told.
CANCELED_VOUCHER_NUMBER = _(
    "This is the number of a voucher that was canceled. Give the number of the "
    "parcel that is sent."
)


@transaction.atomic
def add_tracking_info(
    order: Order,
    tracking_number: str,
    shipping_carrier: str,
    *,
    auto_update_status: bool = True,
) -> Order:
    order = Order.objects.select_for_update().get(pk=order.pk)
    if ShippingService.is_canceled_number(
        order, tracking_number, shipping_carrier
    ):
        raise CanceledVoucherNumberError(tracking_number)
    order.add_tracking_info(tracking_number, shipping_carrier)

    if auto_update_status:
        advance_to_shipped(order)

    order.refresh_from_db()
    return order


def advance_to_shipped(order: Order) -> None:
    """Move *order*, read under its row lock, to SHIPPED: from PENDING in one
    act, with nothing said to the customer of the step between."""
    # Not "final" — SHIPPED is mid-flight, and the documented
    # terminal set is COMPLETED/CANCELED/REFUNDED. These are the
    # statuses that need no advance when tracking lands: already at
    # or past SHIPPED, or ended somewhere this must not walk out of.
    no_advance_needed = {
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
        OrderStatus.RETURNED,
        OrderStatus.REFUNDED,
    }

    if order.status in no_advance_needed:
        pass
    elif order.status == OrderStatus.PROCESSING:
        OrderLifecycleService.update_order_status(order, OrderStatus.SHIPPED)
    elif order.status == OrderStatus.PENDING:
        # Two-hop chain → suppress the intermediate PROCESSING
        # email + WS toast. The customer cares that the order has
        # SHIPPED; getting "your order is being prepared" then
        # "your order is shipped" within the same second is the
        # admin path's only remaining duplicate. The PROCESSING
        # transition still fires the signal + OrderHistory row,
        # only the user-visible dispatches are skipped.
        OrderLifecycleService.suppress_customer_status_notifications(
            order, OrderStatus.PROCESSING.value
        )
        OrderLifecycleService.update_order_status(order, OrderStatus.PROCESSING)
        OrderLifecycleService.update_order_status(order, OrderStatus.SHIPPED)
    else:
        try:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
        except ValueError, InvalidStatusTransitionError:
            logger.warning(
                "Could not update order %s to SHIPPED status from %s",
                order.id,
                order.status,
            )
