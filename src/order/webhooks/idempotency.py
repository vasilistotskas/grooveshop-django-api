"""The mark that makes a Stripe event apply to an order once.

Stripe redelivers events, so each receiver that changes an order records the
event id on the order's metadata, in the same transaction as its change, and
a delivery that finds the mark does nothing. The caller holds the order's row
lock (``select_for_update``) and saves ``metadata`` with the rest of its
change, so the mark commits or rolls back with it.
"""

import logging

from order.models.order import Order

logger = logging.getLogger(__name__)


def processed_key(event_id: str) -> str:
    return f"webhook_processed_{event_id}"


def already_processed(order: Order, event_id: str) -> bool:
    """Whether *order* already carries the mark of *event_id*; logs it when it
    does."""
    if order.metadata and order.metadata.get(processed_key(event_id)):
        logger.info(
            "Webhook %s already processed for order %s, skipping",
            event_id,
            order.id,
        )
        return True
    return False


def mark_processed(order: Order, event_id: str) -> None:
    """Set the mark of *event_id* on *order*'s metadata; the caller saves."""
    if not order.metadata:
        order.metadata = {}
    order.metadata[processed_key(event_id)] = True
