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
from order.webhooks.stripe import payment_tries
from order.webhooks.stripe.lookup import _gift_card_purchase_for_intent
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
    """Handle Stripe payment failure webhook.

    Stripe reports each refused card, also one refused inside the hosted page
    of a session that stays open: there the next card may pay. So only the
    intent the order itself holds (``payment_id``) fails its payment. The
    refusal of another intent bound to the order leaves its line on the
    history (``payment_tries``) and nothing else.
    """
    logger.debug("Processing payment_intent.payment_failed webhook")

    try:
        event: Event = kwargs["event"]
        payment_intent = event.data["object"]
        payment_intent_id = payment_intent["id"]
        intent_metadata = payment_intent.get("metadata")
        note = payment_tries.refusal_note(payment_intent)
        event_id = event.id
    except KeyError, TypeError:
        # Malformed payload only. A failure in the processing below must
        # reach dj-stripe so the Event row rolls back and Stripe redelivers.
        logger.exception(
            "Malformed payment_intent.payment_failed payload",
        )
        return

    logger.info("Stripe payment failed: %s", payment_intent_id)

    with transaction.atomic():
        # Gift-card purchases are NOT orders: one that waits for its payment
        # is flagged failed, any other keeps its status.
        purchase = _gift_card_purchase_for_intent(payment_intent_id)
        if purchase:
            if purchase.status == GiftCardPurchaseStatus.PENDING:
                purchase.status = GiftCardPurchaseStatus.FAILED
                purchase.save(update_fields=["status"])
            logger.info(
                "Gift card purchase %s: payment refused, status %s",
                purchase.uuid,
                purchase.status,
            )
            return

        order = payment_tries.locked_order(payment_intent_id, intent_metadata)
        if order is not None:
            # Event-level idempotency: Stripe may redeliver the same event.
            if payment_tries.already_told(order, event_id):
                return
            if order.payment_id != payment_intent_id:
                payment_tries.tell(order, event_id, note)
                return
            mark_processed(order, event_id)
            order.save(update_fields=["metadata"])

        outcome = PaymentSettlementService.handle_payment_failed(
            payment_intent_id
        )
        if outcome is None:
            return

        # A stale failure against a settled payment, or a repeat, must
        # not tell a customer who paid that their payment failed: their
        # timeline shows PAYMENT rows, never a note.
        if outcome.applied:
            OrderHistory.log_payment_update(
                order=outcome.order,
                previous_value={
                    "payment_status": outcome.previous_payment_status
                },
                new_value={
                    "payment_status": PaymentStatus.FAILED,
                    "payment_id": payment_intent_id,
                },
            )
        else:
            payment_tries.tell(outcome.order, event_id, note)


@djstripe_receiver("payment_intent.requires_action")
@with_tenant_schema_from_event
def handle_stripe_payment_requires_action(sender, **kwargs):
    """Handle Stripe ``payment_intent.requires_action`` webhook.

    Every prompt leaves its line on the order's history, once per event. Only
    the intent the order itself holds touches ``payment_status``, and only
    PROCESSING goes back to PENDING: a delayed ``requires_action`` arriving
    after a ``succeeded`` event would otherwise overwrite ``COMPLETED``,
    leaving the order paid-but-not-paid and the customer with no signal. As
    in ``handle_stripe_payment_failed``, a processing error propagates, so
    Stripe redelivers the event.
    """
    logger.debug("Processing payment_intent.requires_action webhook")

    try:
        event: Event = kwargs["event"]
        payment_intent = event.data["object"]
        payment_intent_id = payment_intent["id"]
        intent_metadata = payment_intent.get("metadata")
        event_id = event.id
    except KeyError, TypeError:
        logger.exception(
            "Malformed payment_intent.requires_action payload",
        )
        return

    logger.info("Stripe payment requires action: %s", payment_intent_id)

    with transaction.atomic():
        purchase = _gift_card_purchase_for_intent(payment_intent_id)
        if purchase:
            logger.info(
                "Gift card purchase %s: payment requires action, status %s",
                purchase.uuid,
                purchase.status,
            )
            return

        order = payment_tries.locked_order(payment_intent_id, intent_metadata)
        if order is None:
            logger.error(
                "Order not found for payment_intent: %s", payment_intent_id
            )
            return

        if payment_tries.already_told(order, event_id):
            return

        if (
            order.payment_id == payment_intent_id
            and order.payment_status == PaymentStatus.PROCESSING
        ):
            order.payment_status = PaymentStatus.PENDING
            order.save(update_fields=["payment_status"])
        payment_tries.tell(
            order, event_id, payment_tries.prompt_note(payment_intent_id)
        )
