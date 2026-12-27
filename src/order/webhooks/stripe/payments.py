"""Stripe payment intent receivers: succeeded, failed, requires action, polled,
and the charge fee.
"""

import logging
from typing import Any

from django.db import transaction
from django.dispatch import receiver
from djmoney.money import Money
from djstripe.event_handlers import djstripe_receiver
from djstripe.models import Event

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.models import GiftCardPurchase
from giftcard.services import GiftCardService
from order.enum.status import (
    PaymentStatus,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.cart_clear import (
    lock_cart_for_order_id,
)
from order.payments.payment_fees import (
    record_stripe_charge_fee,
    record_stripe_fee_for_intent,
)
from order.payments.provider import money_from_minor_units
from order.payments.service import PaymentSettlementService
from order.signals import (
    order_stripe_payment_polled,
    payment_without_order_found,
)
from order.tasks.email import (
    alert_payment_without_order_task,
)
from order.webhooks.idempotency import already_processed, mark_processed
from order.webhooks.stripe_tenant import with_tenant_schema_from_event
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


@djstripe_receiver("payment_intent.succeeded")
@with_tenant_schema_from_event
def handle_stripe_payment_succeeded(sender, **kwargs):
    """Handle Stripe payment success webhook.

    This receiver runs inside dj-stripe's webhook ``transaction.atomic``
    block, so a failure here rolls back BOTH our idempotency mark and
    dj-stripe's ``Event`` row — Stripe then redelivers and we reprocess
    cleanly. We therefore must let processing errors PROPAGATE (G0231):
    swallowing them would commit the ``webhook_processed`` mark against a
    charged-but-unrecorded order that Stripe never retries (a redelivery
    early-returns on the existing Event id), stranding it at PENDING until
    ``auto_cancel_stuck_pending_orders`` cancels it 24h later with no
    refund and no alert.
    """
    logger.debug("Processing payment_intent.succeeded webhook")

    try:
        event: Event = kwargs["event"]
        payment_intent = event.data["object"]
        payment_intent_id = payment_intent["id"]
        latest_charge_id = payment_intent.get("latest_charge")
        # What Stripe actually collected, for the payment ledger.
        captured = money_from_minor_units(
            payment_intent["amount_received"], payment_intent["currency"]
        )
        event_id = event.id
    except KeyError, TypeError:
        # Malformed event payload — a redelivery carries the same bad body,
        # so log and drop rather than 500-looping Stripe. Nothing has been
        # committed at this point.
        logger.exception("Malformed payment_intent.succeeded event")
        return

    logger.info("Stripe payment succeeded: %s", payment_intent_id)

    # Gift-card purchases are NOT orders — resolve them first and stop.
    # ``complete_purchase`` is idempotent (status guard), so webhook
    # redeliveries are harmless.

    purchase = (
        GiftCardPurchase.objects.select_for_update()
        .filter(payment_id=payment_intent_id)
        .first()
    )
    if purchase:
        # One payment, one thing: an intent an order also carries is not
        # a gift-card payment, whatever created the purchase row.
        if Order.objects.filter(payment_id=payment_intent_id).exists():
            logger.error(
                "Payment intent %s belongs to both gift-card purchase %s "
                "and an order — not issuing the card",
                payment_intent_id,
                purchase.uuid,
            )
            return
        GiftCardService.complete_purchase(
            purchase, payment_id=payment_intent_id
        )
        logger.info(
            "Gift card purchase %s completed via webhook", purchase.uuid
        )
        return

    # Lock the order's cart BEFORE the order row (same lock order as
    # checkout, #839), then idempotency-mark and settle in one atomic
    # transaction so the paid order and its cleared cart commit together.
    # NO try/except around the processing section: any error must
    # propagate so dj-stripe's outer atomic rolls back the mark + Event
    # row and Stripe redelivers (G0231).
    intent_metadata = payment_intent.get("metadata")
    with transaction.atomic():
        target = PaymentSettlementService.order_target_for_stripe_intent(
            payment_intent_id, intent_metadata
        )
        if target is not None:
            # The cart before the order, since the idempotency mark below
            # locks the order; settlement locks both again, which is free.
            lock_cart_for_order_id(target["pk"])
            order = (
                Order.objects.select_for_update()
                .filter(pk=target["pk"])
                .first()
            )
            if order:
                if already_processed(order, event_id):
                    # The payment this event reports may be on an order still
                    # unconfirmed: confirm it (a no-op otherwise).
                    OrderLifecycleService.confirm(order)
                    return
                mark_processed(order, event_id)
                order.save(update_fields=["metadata"])
        outcome = PaymentSettlementService.handle_payment_succeeded(
            payment_intent_id,
            captured=captured,
            metadata=intent_metadata,
        )

    announce_stripe_payment_applied(outcome)
    record_stripe_fee_for_intent(payment_intent_id, latest_charge_id)


@djstripe_receiver(["charge.succeeded", "charge.updated"])
@with_tenant_schema_from_event
def handle_stripe_charge_fee(sender, **kwargs):
    """Record what Stripe charged for a payment
    (``order.payments.payment_fees``).

    ``charge.updated`` is as much a fee event as ``charge.succeeded``: a
    payment method that settles later attaches its balance transaction then.
    A failure propagates, so Stripe redelivers it: this receiver does
    nothing else.
    """
    event: Event = kwargs["event"]
    record_stripe_charge_fee(event.data["object"])


def announce_stripe_payment_applied(outcome) -> None:
    """What follows a Stripe payment the order service handled: the order's
    confirmation (``OrderLifecycleService.confirm``).

    Shared by the webhook and by the polled-status path
    (``handle_stripe_payment_polled``), which settles through the same
    ``PaymentSettlementService.handle_payment_succeeded``. A stale event or
    a repeat still confirms an order paid but not yet confirmed, and
    ``confirm`` leaves a confirmed, unpaid or canceled order as it is. The
    payment's history row is written by the settlement itself.
    """
    if outcome is None:
        return
    OrderLifecycleService.confirm(outcome.order)


@receiver(
    order_stripe_payment_polled,
    dispatch_uid="order.handle_stripe_payment_polled",
)
def handle_stripe_payment_polled(
    sender: Any, outcome, payment_intent_id: str, **kwargs: Any
) -> None:
    """A poll put a Stripe payment through the order service: announce it
    as the webhook announces its own."""
    announce_stripe_payment_applied(outcome)


@receiver(
    payment_without_order_found,
    dispatch_uid="order.handle_payment_without_order_found",
)
def handle_payment_without_order_found(
    sender: Any, payment_id: str, captured: Money, **kwargs: Any
) -> None:
    """Queue the alert about a payment no order carries, after the
    webhook's transaction commits."""
    tenant_celery.dispatch_on_commit(
        alert_payment_without_order_task,
        kwargs={
            "payment_id": payment_id,
            "amount": str(captured.amount),
            "currency": str(captured.currency),
        },
    )


@djstripe_receiver("payment_intent.payment_failed")
@with_tenant_schema_from_event
def handle_stripe_payment_failed(sender, **kwargs):
    """Handle Stripe payment failure webhook."""
    logger.debug("Processing payment_intent.payment_failed webhook")

    try:
        event: Event = kwargs["event"]
        payment_intent = event.data["object"]
        payment_intent_id = payment_intent["id"]
        intent_metadata = payment_intent.get("metadata")
        event_id = event.id

        logger.info("Stripe payment failed: %s", payment_intent_id)

        # Gift-card purchases are NOT orders — flag them failed and stop.

        purchase = GiftCardPurchase.objects.filter(
            payment_id=payment_intent_id,
            status=GiftCardPurchaseStatus.PENDING,
        ).first()
        if purchase:
            purchase.status = GiftCardPurchaseStatus.FAILED
            purchase.save(update_fields=["status"])
            logger.info("Gift card purchase %s failed", purchase.uuid)
            return

        # Event-level idempotency: Stripe may redeliver the same event.
        # A customer who has moved on to a retry (payment_id already
        # overwritten with the new intent) must not get a second
        # failure email from a late redelivery of the old one.
        with transaction.atomic():
            target = PaymentSettlementService.order_target_for_stripe_intent(
                payment_intent_id, intent_metadata
            )
            if target is not None:
                order_lookup = (
                    Order.objects.select_for_update()
                    .filter(pk=target["pk"])
                    .first()
                )
                if order_lookup:
                    if already_processed(order_lookup, event_id):
                        return
                    mark_processed(order_lookup, event_id)
                    order_lookup.save(update_fields=["metadata"])

            outcome = PaymentSettlementService.handle_payment_failed(
                payment_intent_id,
                metadata=intent_metadata,
            )

            # A stale failure against a settled payment, or a repeat, must
            # not tell a customer who paid that their payment failed.
            if outcome and outcome.applied:
                order = outcome.order
                OrderHistory.log_payment_update(
                    order=order,
                    previous_value={
                        "payment_status": outcome.previous_payment_status
                    },
                    new_value={
                        "payment_status": PaymentStatus.FAILED,
                        "payment_id": payment_intent_id,
                    },
                )

    except KeyError, TypeError:
        # Malformed payload only — see charge.refunded above. A failure in
        # the processing below must reach dj-stripe so the Event row rolls
        # back and Stripe redelivers.
        logger.exception(
            "Malformed payment_intent.payment_failed payload",
        )


@djstripe_receiver("payment_intent.requires_action")
@with_tenant_schema_from_event
def handle_stripe_payment_requires_action(sender, **kwargs):
    """Handle Stripe ``payment_intent.requires_action`` webhook.

    Stripe redelivers events on retry; this handler must be idempotent
    AND must not regress a terminal payment_status. A delayed
    ``requires_action`` arriving after a ``succeeded`` event would
    otherwise overwrite ``COMPLETED`` back to ``PENDING`` — leaving the
    order paid-but-not-paid and the customer with no signal.
    """
    logger.debug("Processing payment_intent.requires_action webhook")

    try:
        event: Event = kwargs["event"]
        payment_intent = event.data["object"]
        payment_intent_id = payment_intent["id"]
        intent_metadata = payment_intent.get("metadata")
        event_id = event.id

        logger.info("Stripe payment requires action: %s", payment_intent_id)

        with transaction.atomic():
            target = PaymentSettlementService.order_target_for_stripe_intent(
                payment_intent_id, intent_metadata
            )
            order = (
                Order.objects.select_for_update()
                .filter(pk=target["pk"])
                .first()
                if target is not None
                else None
            )
            if order is None:
                logger.error(
                    "Order not found for payment_intent: %s", payment_intent_id
                )
                return

            if already_processed(order, event_id):
                return

            # Only relax PROCESSING/PENDING back to PENDING — never
            # walk back COMPLETED/FAILED/REFUNDED. Webhook redelivery
            # ordering is not guaranteed.
            if order.payment_status not in (
                PaymentStatus.PROCESSING,
                PaymentStatus.PENDING,
            ):
                logger.info(
                    "requires_action ignored: order=%s already in "
                    "payment_status=%s (event=%s)",
                    order.id,
                    order.payment_status,
                    event_id,
                    extra={
                        "order_id": order.id,
                        "payment_status": order.payment_status,
                        "event_id": event_id,
                    },
                )
                mark_processed(order, event_id)
                order.save(update_fields=["metadata"])
                return

            previous_payment_status = order.payment_status
            order.payment_status = PaymentStatus.PENDING
            mark_processed(order, event_id)
            order.save(update_fields=["payment_status", "metadata"])

        OrderHistory.log_note(
            order=order,
            note=(
                f"Payment requires additional action (3D Secure, etc.) - "
                f"Payment ID: {payment_intent_id}"
            ),
        )
        logger.info(
            "Stripe payment_intent.requires_action handled",
            extra={
                "order_id": order.id,
                "payment_intent_id": payment_intent_id,
                "previous_payment_status": str(previous_payment_status),
                "event_id": event_id,
            },
        )

    except Exception:
        logger.exception(
            "Error handling payment_intent.requires_action",
        )
