"""Stripe Checkout session receivers: completed and expired."""

import logging

from django.db import transaction
from djstripe.event_handlers import djstripe_receiver
from djstripe.models import Event

from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    PaymentStatus,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.cart_clear import (
    lock_cart_for_order_id,
)
from order.payments.provider import money_from_minor_units
from order.payments.service import PaymentSettlementService
from order.payments.stripe_settlement import settle_paid_checkout_session
from order.webhooks.idempotency import already_processed, mark_processed
from order.webhooks.stripe_tenant import with_tenant_schema_from_event

logger = logging.getLogger(__name__)


@djstripe_receiver("checkout.session.completed")
@with_tenant_schema_from_event
def handle_stripe_checkout_completed(sender, **kwargs):
    """Handle Stripe checkout session completion webhook.

    This receiver runs inside dj-stripe's webhook ``transaction.atomic``
    block, so processing errors must PROPAGATE (G0231), exactly as in
    ``handle_stripe_payment_succeeded``. Swallowing them let dj-stripe
    commit the ``Event`` row for a session the customer had already paid
    for: the mutations here roll back to their savepoint, Stripe's
    redelivery early-returns on the existing event id, and the order sits
    at PENDING until ``auto_cancel_stuck_pending_orders`` cancels it a day
    later with no refund and no alert. The sibling
    ``payment_intent.succeeded`` event is not a safety net — it resolves
    the order by ``payment_id``, which only ``mark_as_paid`` writes, inside
    the block that rolled back.
    """
    logger.debug("Processing checkout.session.completed webhook")

    try:
        event: Event = kwargs["event"]
        session_data = event.data["object"]
        session_id = session_data["id"]
        payment_intent_id = session_data.get("payment_intent")
        payment_status = session_data.get("payment_status")
        # What Stripe actually collected, for the payment ledger.
        captured = (
            money_from_minor_units(
                session_data["amount_total"], session_data["currency"]
            )
            if payment_status == "paid"
            else None
        )
        event_id = event.id
    except KeyError, TypeError:
        # Malformed payload — a redelivery carries the same bad body, so
        # propagating would only spin. Drop it, like the sibling handler.
        logger.exception(
            "Malformed checkout.session.completed payload",
        )
        return

    logger.info("Checkout session completed: %s", session_id)

    order_id = session_data.get("metadata", {}).get("order_id")

    if not order_id:
        logger.warning("No order_id in session metadata: %s", session_id)
        return

    # Lock the cart BEFORE the order row (same lock order as checkout,
    # #839) when settling a paid session, then perform all state mutations
    # inside the same transaction so the paid order and its cleared cart
    # commit together.
    with transaction.atomic():
        takes_lines = payment_status == "unpaid" or (
            payment_status == "paid" and bool(payment_intent_id)
        )
        cart = lock_cart_for_order_id(order_id) if takes_lines else None
        try:
            order = Order.objects.select_for_update().get(id=order_id)
        except Order.DoesNotExist:
            logger.error(
                "Order %s not found for session %s", order_id, session_id
            )
            return

        if already_processed(order, event_id):
            # An order its session paid may still be unconfirmed: confirm
            # it (a no-op otherwise).
            OrderLifecycleService.confirm(order)
            return

        mark_processed(order, event_id)

        if payment_status == "paid" and payment_intent_id:
            settle_paid_checkout_session(
                order,
                session_id=session_id,
                payment_intent_id=payment_intent_id,
                captured=captured,
                cart=cart,
            )

        elif payment_status == "unpaid":
            # The same settled-state guard the "paid" arm carries, and
            # here it includes COMPLETED: writing PENDING over ANY
            # settled state is a regression. Stripe retries a failed
            # delivery 24 times — one attempt plus 23 hourly retries
            # until a 2xx — which reaches as far as
            # auto_cancel_stuck_pending_orders' own 24h default. A late
            # retry would otherwise put a cancelled order back to
            # "awaiting payment" and let the checkout endpoints open a
            # fresh provider session for it.
            if order.payment_status in SETTLED_PAYMENT_STATUSES:
                logger.warning(
                    "Ignoring unpaid checkout.session.completed for order "
                    "%s: payment_status already %s",
                    order.id,
                    order.payment_status,
                )
                order.save(update_fields=["metadata"])
                return

            if not PaymentSettlementService.record_payment_submitted(
                order, cart, session_id=session_id
            ):
                # An older session's: the order's payment is the link
                # opened since, and its state is not this event's to write.
                order.save(update_fields=["metadata"])
                return

            order.payment_status = PaymentStatus.PENDING
            order.save(update_fields=["payment_status", "metadata"])

            logger.warning(
                "Checkout session completed but payment is unpaid: %s",
                session_id,
            )


@djstripe_receiver("checkout.session.expired")
@with_tenant_schema_from_event
def handle_stripe_checkout_expired(sender, **kwargs):
    """Handle Stripe ``checkout.session.expired`` webhook.

    Stripe redelivers expirations; lock the row and idempotency-check
    so redeliveries don't append duplicate "session expired" history
    rows or thrash the metadata flag.
    """
    logger.debug("Processing checkout.session.expired webhook")

    try:
        event: Event = kwargs["event"]
        session_data = event.data["object"]
        session_id = session_data["id"]
        event_id = event.id
        order_id = session_data.get("metadata", {}).get("order_id")

        logger.info("Checkout session expired: %s", session_id)

        if not order_id:
            return

        with transaction.atomic():
            order = (
                Order.objects.select_for_update().filter(id=order_id).first()
            )
            if order is None:
                logger.error(
                    "Order %s not found for expired session %s",
                    order_id,
                    session_id,
                )
                return

            if already_processed(order, event_id):
                return

            if order.is_paid:
                return

            # The recorded session is the order's live one: an expired
            # session is never written over it. A session that lost a
            # concurrent request, or one that expired before the current
            # one was opened, would otherwise make the next request mint
            # a second payable session (#643).
            mark_processed(order, event_id)
            order.save(update_fields=["metadata"])

        OrderHistory.log_note(
            order=order,
            note=f"Checkout session expired: {session_id}",
        )

        logger.info(
            "Marked order %s checkout session as expired",
            order_id,
            extra={
                "order_id": order.id,
                "session_id": session_id,
                "event_id": event_id,
            },
        )

    except Exception:
        logger.exception("Error handling checkout.session.expired")
