import logging
from typing import Any

from django.db import transaction
from django.dispatch import receiver
from django.utils.translation import gettext
from djmoney.money import Money
from djstripe.event_handlers import djstripe_receiver
from djstripe.models import Event

from emails.send import send_email
from order.emails import RefundFailed
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    PaymentStatus,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.cart_clear import (
    lock_cart_for_order_id,
)
from order.payments.disputes import announce_chargeback
from order.payments.payment import StripePaymentProvider, money_from_minor_units
from order.payments.payment_fees import (
    record_stripe_charge_fee,
    record_stripe_fee_for_intent,
)
from order.payments.payment_ledger import (
    PaymentLedger,
)
from order.payments.service import PaymentSettlementService
from order.payments.stripe_settlement import settle_paid_checkout_session
from order.payments.webhooks.stripe_tenant import with_tenant_schema_from_event
from order.refunds.service import RefundService
from order.signals import (
    order_refunded,
    order_stripe_payment_polled,
    payment_without_order_found,
)
from order.tasks.email import (
    alert_payment_without_order_task,
    send_dispute_notification_email,
)
from tenant.celery import dispatch_on_commit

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
    from giftcard.models import GiftCardPurchase

    purchase = (
        GiftCardPurchase.objects.select_for_update()
        .filter(payment_id=payment_intent_id)
        .first()
    )
    if purchase:
        from giftcard.services import GiftCardService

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
        target = PaymentSettlementService._order_target_for_stripe_intent(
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
                if order.metadata and order.metadata.get(
                    f"webhook_processed_{event_id}"
                ):
                    logger.info(
                        "Webhook %s already processed for order %s, skipping",
                        event_id,
                        order.id,
                    )
                    # The payment this event reports may be on an order still
                    # unconfirmed: confirm it (a no-op otherwise).
                    OrderLifecycleService.confirm(order)
                    return
                if not order.metadata:
                    order.metadata = {}
                order.metadata[f"webhook_processed_{event_id}"] = True
                order.save(update_fields=["metadata"])
        outcome = PaymentSettlementService.handle_payment_succeeded(
            payment_intent_id,
            captured=captured,
            metadata=intent_metadata,
        )

    announce_stripe_payment_applied(outcome, payment_intent_id)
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


def announce_stripe_payment_applied(outcome, payment_intent_id: str) -> None:
    """What follows a Stripe payment the order service handled: the history
    row when it applied the payment, and the order's confirmation.

    Shared by the webhook and by the polled-status path
    (``handle_stripe_payment_polled``), which settles
    through the same ``PaymentSettlementService.handle_payment_succeeded``. A stale
    event or a repeat writes no history row, and still confirms an order
    paid but not yet confirmed (``OrderLifecycleService.confirm``, which
    leaves a confirmed, unpaid or canceled order as it is).
    """
    if outcome is None:
        return
    order = outcome.order
    if outcome.applied:
        OrderHistory.log_payment_update(
            order=order,
            previous_value={"payment_status": outcome.previous_payment_status},
            new_value={
                "payment_status": PaymentStatus.COMPLETED,
                "payment_id": payment_intent_id,
            },
        )
    OrderLifecycleService.confirm(order)


@receiver(
    order_stripe_payment_polled,
    dispatch_uid="order.handle_stripe_payment_polled",
)
def handle_stripe_payment_polled(
    sender: Any, outcome, payment_intent_id: str, **kwargs: Any
) -> None:
    """A poll put a Stripe payment through the order service: announce it
    as the webhook announces its own."""
    announce_stripe_payment_applied(outcome, payment_intent_id)


@receiver(
    payment_without_order_found,
    dispatch_uid="order.handle_payment_without_order_found",
)
def handle_payment_without_order_found(
    sender: Any, payment_id: str, captured: Money, **kwargs: Any
) -> None:
    """Queue the alert about a payment no order carries, after the
    webhook's transaction commits."""
    dispatch_on_commit(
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
        payment_intent_id = event.data["object"]["id"]
        event_id = event.id

        logger.info("Stripe payment failed: %s", payment_intent_id)

        # Gift-card purchases are NOT orders — flag them failed and stop.
        from giftcard.enum import GiftCardPurchaseStatus
        from giftcard.models import GiftCardPurchase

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
        already_processed = False
        with transaction.atomic():
            order_lookup = (
                Order.objects.select_for_update()
                .filter(payment_id=payment_intent_id)
                .first()
            )
            if order_lookup:
                if order_lookup.metadata and order_lookup.metadata.get(
                    f"webhook_processed_{event_id}"
                ):
                    logger.info(
                        "Webhook %s already processed for order %s, skipping",
                        event_id,
                        order_lookup.id,
                    )
                    already_processed = True
                else:
                    if not order_lookup.metadata:
                        order_lookup.metadata = {}
                    order_lookup.metadata[f"webhook_processed_{event_id}"] = (
                        True
                    )
                    order_lookup.save(update_fields=["metadata"])

        if already_processed:
            return

        outcome = PaymentSettlementService.handle_payment_failed(
            payment_intent_id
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
        payment_intent_id = event.data["object"]["id"]
        event_id = event.id

        logger.info("Stripe payment requires action: %s", payment_intent_id)

        with transaction.atomic():
            order = (
                Order.objects.select_for_update()
                .filter(payment_id=payment_intent_id)
                .first()
            )
            if order is None:
                logger.error(
                    "Order not found for payment_intent: %s", payment_intent_id
                )
                return

            if order.metadata and order.metadata.get(
                f"webhook_processed_{event_id}"
            ):
                logger.info(
                    "Webhook %s already processed for order %s, skipping",
                    event_id,
                    order.id,
                )
                return

            # Only relax PROCESSING/PENDING back to PENDING — never
            # walk back COMPLETED/FAILED/REFUNDED. Webhook redelivery
            # ordering is not guaranteed.
            if order.payment_status not in (
                PaymentStatus.PROCESSING,
                PaymentStatus.PENDING,
            ):
                logger.warning(
                    "requires_action ignored: order=%s already in terminal "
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
                return

            previous_payment_status = order.payment_status
            order.payment_status = PaymentStatus.PENDING
            if not order.metadata:
                order.metadata = {}
            order.metadata[f"webhook_processed_{event_id}"] = True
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


def _locked_order_for_stripe_intent(payment_intent_id: str) -> Order | None:
    """The order a Stripe PaymentIntent was paid for, locked.

    The ledger's CHARGE row (provider Stripe, reference the intent) names
    its order whichever intent ``Order.payment_id`` points at: an order
    paid twice keeps its FIRST intent there, so a refund, a failed refund or
    a dispute on the second would find nothing by ``payment_id``. An order
    whose payment has not been recorded yet (its ``payment_intent.succeeded``
    still in flight; ``payment_id`` is set when the intent is created) has no
    row, and is found by ``payment_id``, which is how the refund handler
    tells "not recorded yet, redeliver" from "not ours". Call inside
    ``transaction.atomic``.
    """
    order_id = (
        PaymentTransaction.objects.filter(
            kind=PaymentTransactionKind.CHARGE,
            provider=StripePaymentProvider.code,
            provider_reference=payment_intent_id,
        )
        .values_list("order_id", flat=True)
        .first()
    )
    orders = Order.objects.select_for_update()
    if order_id is not None:
        return orders.filter(pk=order_id).first()
    return orders.filter(payment_id=payment_intent_id).first()


def _gift_card_purchase_for_intent(payment_intent_id: str):
    """The gift-card purchase paid by this PaymentIntent (locked), or
    ``None``. A purchase is not an order: a refund or dispute of its payment
    has to reach the card, which the order lookups never find."""
    from giftcard.models import GiftCardPurchase

    return (
        GiftCardPurchase.objects.select_for_update()
        .filter(payment_id=payment_intent_id)
        .first()
    )


@djstripe_receiver("charge.refunded")
@with_tenant_schema_from_event
def handle_stripe_charge_refunded(sender, **kwargs):
    """Handle Stripe ``charge.refunded`` for a gift card PURCHASE.

    The event carries the charge's CUMULATIVE ``amount_refunded`` and no
    refund id: enough to void a purchased gift card once the refunds reach
    the purchase amount, and not enough to book a refund on an order's
    ledger, which is keyed on the refund id. An order's refunds are booked
    from the refund events (:func:`handle_stripe_refund_made`), one row per
    refund id, the key every other path books under.
    """
    logger.debug("Processing charge.refunded webhook")

    try:
        event: Event = kwargs["event"]
        charge = event.data["object"]
        payment_intent_id = charge.get("payment_intent") or ""
        currency = charge["currency"]
        refunded_to_date = money_from_minor_units(
            int(charge["amount_refunded"]), currency
        )
        if not payment_intent_id:
            return

        with transaction.atomic():
            purchase = _gift_card_purchase_for_intent(payment_intent_id)
            if purchase is None:
                return
            # A gift card is the whole purchase: it is voided once the
            # refunds reach the purchase amount (cumulative on the
            # charge), exactly as for a Viva refund.
            purchase.refunded_amount = max(
                purchase.refunded_amount, refunded_to_date.amount
            )
            purchase.save(update_fields=["refunded_amount"])
            if purchase.refunded_amount >= purchase.amount.amount:
                from giftcard.services import GiftCardService

                GiftCardService.handle_purchase_reversal(purchase)

    except KeyError, TypeError:
        # Malformed payload only. Everything else must PROPAGATE (G0231):
        # this runs inside dj-stripe's webhook atomic, so swallowing
        # commits the Event row and Stripe never redelivers.
        logger.exception("Malformed charge.refunded payload")


@djstripe_receiver("refund.created")
@djstripe_receiver("refund.updated")
@with_tenant_schema_from_event
def handle_stripe_refund_made(sender, **kwargs):
    """Book a Stripe refund of an order's payment on the ledger, keyed on
    its refund id (``re_...``): the one key the in-app refund, the
    reconciliation lookup and ``refund.failed`` use, so a refund is one
    row however it arrives (docs.stripe.com/refunds: ``charge.refunded``
    says to listen to ``refund.created`` for the refund itself).

    ``succeeded`` and ``pending`` are a refund made; ``failed``,
    ``canceled`` and ``requires_action`` are not (a failure is
    :func:`handle_stripe_refund_failed`). Which it is comes from Stripe's
    current state of the refund, never from the event, so the two handlers
    cannot disagree. A refund this app made is already
    in the ledger under the same id, so its event adds nothing, and so
    does a redelivery. One nobody claimed settles the PENDING attempt that
    matches it (``RefundService.book_refund``).

    ``Order.status`` is intentionally NOT changed: deciding whether a
    refund means the goods came back is a business call.
    """
    logger.debug("Processing Stripe refund webhook")

    try:
        event: Event = kwargs["event"]
        refund = event.data["object"]
        refund_id = refund["id"]
        # The refund's status NOW, not the event's snapshot of it: a
        # ``pending`` created event processed after the failure must not
        # book a refund that failed. A Stripe error propagates, so Stripe
        # redelivers the event.
        current = StripePaymentProvider().retrieve_refund(refund_id)
        if (
            current.status
            not in StripePaymentProvider._ACCEPTED_REFUND_STATUSES
        ):
            return

        payment_intent_id = refund.get("payment_intent") or ""
        if not payment_intent_id:
            logger.warning(
                "Refund %s has no payment_intent: skipping", refund_id
            )
            return
        refunded = money_from_minor_units(
            int(refund["amount"]), refund["currency"]
        )

        with transaction.atomic():
            if _gift_card_purchase_for_intent(payment_intent_id) is not None:
                return
            order = _locked_order_for_stripe_intent(payment_intent_id)
            if order is None:
                logger.warning(
                    "No order found for refunded payment_intent %s (refund %s)",
                    payment_intent_id,
                    refund_id,
                )
                return
            charge = PaymentTransaction.objects.filter(
                order=order,
                kind=PaymentTransactionKind.CHARGE,
                provider=StripePaymentProvider.code,
                provider_reference=payment_intent_id,
            ).first()
            if charge is None:
                # Raised, not logged: the payment's own event may still be
                # on its way, and a 200 would make Stripe never redeliver
                # this refund.
                raise ValueError(
                    f"Refund {refund_id} names payment {payment_intent_id} "
                    f"of order {order.id}, which the ledger does not hold yet"
                )
            previous_payment_status = order.payment_status
            # The attempt this refund was made for names itself in the
            # refund's metadata (``refund_payment`` puts it there): link
            # that one, never an older attempt of the same amount. A refund
            # that carries the key is that attempt's or nobody's, so it is
            # never matched by amount; one without it (a dashboard refund)
            # is matched by amount.
            key = StripePaymentProvider.refund_attempt_key(current)
            attempt = (
                RefundAttempt.objects.live()
                .filter(charge=charge)
                .with_provider_key(key)
                .first()
                if key
                else None
            )
            refund_row, created = RefundService.book_refund(
                order,
                charge=charge,
                amount=refunded,
                reference=refund_id,
                attempt=attempt,
                match_attempt=not key,
            )
            if not created:
                return

        OrderHistory.log_payment_update(
            order=order,
            previous_value={"payment_status": str(previous_payment_status)},
            new_value={
                "payment_status": str(order.payment_status),
                "amount_refunded": str(refunded.amount),
                "is_full_refund": order.payment_status
                == PaymentStatus.REFUNDED,
            },
        )

        order_refunded.send(
            sender=Order, order=order, amount=refunded, refund=refund_row
        )

    except KeyError, TypeError:
        # Malformed payload only: see charge.refunded above.
        logger.exception("Malformed refund payload")


@djstripe_receiver("refund.failed")
@djstripe_receiver("refund.updated")
@djstripe_receiver("charge.refund.updated")
@with_tenant_schema_from_event
def handle_stripe_refund_failed(sender, **kwargs):
    """Handle a Stripe refund that was accepted and later FAILED.

    Stripe reports an accepted refund as ``succeeded`` or ``pending`` and
    can move it to ``failed`` afterwards (docs.stripe.com/refunds): the
    money goes back to the merchant's Stripe balance and the merchant must
    pay the customer another way. ``refund.failed``, ``refund.updated`` and
    ``charge.refund.updated`` all carry the Refund object; only a ``failed``
    one matters here.

    The ledger counted that refund when it was accepted, so a reversing
    entry (``REFUND_REVERSAL``, keyed on the refund id so the three events
    and redeliveries book it once) puts the money back as held, and
    ``payment_status`` is derived again. Staff are told on the order and by
    an operational email, because what was released on the strength of the
    refund is NOT taken back: the gift-card credit and the points stay (the
    customer is still owed the money), and the customer email and the
    credit document stand (they record what the merchant owes). Staff pay
    the customer by other means, or refund again once the cause is cleared.
    """
    logger.debug("Processing Stripe refund failure webhook")

    try:
        event: Event = kwargs["event"]
        refund = event.data["object"]
        refund_id = refund["id"]
        # Stripe's current state of the refund, the same rule as
        # ``handle_stripe_refund_made``; an error propagates for redelivery.
        if (
            StripePaymentProvider().retrieve_refund(refund_id).status
            not in StripePaymentProvider._FAILED_REFUND_STATUSES
        ):
            return

        payment_intent_id = refund.get("payment_intent") or ""
        if not payment_intent_id:
            logger.warning(
                "Failed refund %s has no payment_intent — skipping", refund_id
            )
            return
        failed = money_from_minor_units(
            int(refund["amount"]), refund["currency"]
        )
        reason = refund.get("failure_reason") or "unknown"

        with transaction.atomic():
            order = _locked_order_for_stripe_intent(payment_intent_id)
            charge = (
                PaymentTransaction.objects.filter(
                    order=order,
                    kind=PaymentTransactionKind.CHARGE,
                    provider=StripePaymentProvider.code,
                    provider_reference=payment_intent_id,
                ).first()
                if order is not None
                else None
            )
            if order is None or charge is None:
                logger.warning(
                    "No recorded payment for failed refund %s "
                    "(payment_intent=%s)",
                    refund_id,
                    payment_intent_id,
                )
                return

            previous_payment_status = order.payment_status
            try:
                _row, created = RefundService.book_refund_reversal(
                    order,
                    charge=charge,
                    amount=failed,
                    reference=refund_id,
                    description=f"Refund failed: {reason}",
                )
            except ValueError:
                logger.warning(
                    "Failed refund %s: the ledger holds no refund on %s to "
                    "reverse",
                    refund_id,
                    payment_intent_id,
                )
                return
            if not created:
                return

        OrderHistory.log_payment_update(
            order=order,
            previous_value={"payment_status": str(previous_payment_status)},
            new_value={
                "payment_status": str(order.payment_status),
                "refund_failed": refund_id,
                "amount": str(failed.amount),
            },
        )
        note = (
            f"Stripe reported refund {refund_id} of {failed} FAILED "
            f"({reason}): the money was not paid back to the customer and "
            "counts as held again. The customer was told it was refunded; "
            "pay them back another way or refund again once the cause is "
            "cleared. Gift-card credit and points released for it stay."
        )
        OrderHistory.log_note(order=order, note=note)
        try:
            send_email(
                "ops.refund_failed",
                RefundFailed(
                    order_id=order.id,
                    provider="Stripe",
                    refund_id=refund_id,
                    amount=failed,
                    reason=reason,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the failed-refund alert for order %s",
                order.id,
            )

    except KeyError, TypeError:
        # Malformed payload only: see charge.refunded above.
        logger.exception("Malformed refund failure payload")


@djstripe_receiver("charge.dispute.created")
@with_tenant_schema_from_event
def handle_stripe_dispute_created(sender, **kwargs):
    """Handle Stripe dispute creation webhook.

    Looks up the order by charge/payment_id, flags it in metadata so
    staff can see the dispute state in the admin, and dispatches a staff
    notification email.  Order status is NOT changed automatically —
    that is a manual staff decision.
    """
    logger.debug("Processing charge.dispute.created webhook")

    try:
        event: Event = kwargs["event"]
        dispute_data = event.data["object"]
        # Look up by ``payment_intent`` (pi_…), NOT ``charge`` (ch_…):
        # every write to ``Order.payment_id`` in this codebase stores a
        # PaymentIntent id, so matching on the charge id never hits and
        # the whole dispute flow was silently dead (G0232). ``charge`` is
        # retained for the audit note / logs only.
        payment_intent_id = dispute_data.get("payment_intent") or ""
        charge_id = dispute_data.get("charge", "")
        dispute_id = dispute_data.get("id", "")
        reason = dispute_data.get("reason", "")

        logger.warning(
            "Stripe dispute created",
            extra={
                "payment_intent_id": payment_intent_id,
                "charge_id": charge_id,
                "dispute_id": dispute_id,
                "reason": reason,
            },
        )

        if not payment_intent_id:
            logger.error(
                "charge.dispute.created event missing payment_intent: %s",
                event.id,
            )
            return

        event_id = event.id

        # Lock the order row + idempotency-check the event so Stripe
        # redeliveries don't (1) overwrite later dispute fields, or
        # (2) re-trigger the staff notification email.
        with transaction.atomic():
            purchase = _gift_card_purchase_for_intent(payment_intent_id)
            if purchase is not None:
                from giftcard.services import GiftCardService

                GiftCardService.alert_purchase_disputed(purchase, dispute_id)
                return

            order = _locked_order_for_stripe_intent(payment_intent_id)
            if order is None:
                logger.warning(
                    "No order found for disputed payment_intent %s "
                    "(charge=%s, dispute=%s)",
                    payment_intent_id,
                    charge_id,
                    dispute_id,
                )
                return

            if order.metadata and order.metadata.get(
                f"webhook_processed_{event_id}"
            ):
                logger.info(
                    "Webhook %s already processed for order %s, skipping",
                    event_id,
                    order.id,
                )
                return

            # Flag the order for staff review. Do NOT change order
            # status — refund/acceptance is a manual decision.
            if not order.metadata:
                order.metadata = {}
            order.metadata["disputed"] = True
            order.metadata["dispute_id"] = dispute_id
            order.metadata["dispute_reason"] = reason
            order.metadata["dispute_status"] = dispute_data.get("status", "")
            order.metadata[f"webhook_processed_{event_id}"] = True
            order.save(update_fields=["metadata"])

        OrderHistory.log_note(
            order=order,
            note=gettext(
                "Stripe dispute created: dispute_id=%(dispute_id)s, "
                "charge_id=%(charge_id)s, reason=%(reason)s"
            )
            % {
                "dispute_id": dispute_id,
                "charge_id": charge_id,
                "reason": reason,
            },
        )

        logger.warning(
            "Order #%s flagged as disputed",
            order.id,
            extra={
                "order_id": order.id,
                "dispute_id": dispute_id,
                "charge_id": charge_id,
                "reason": reason,
                "event_id": event_id,
            },
        )

        dispatch_on_commit(
            send_dispute_notification_email,
            [order.id, dispute_id, StripePaymentProvider.code],
        )

    except KeyError, TypeError:
        # Malformed payload only — see charge.refunded above. A swallowed
        # failure here flags the dispute in the DB and then loses the
        # staff notification, so nobody works the chargeback before
        # Stripe's evidence deadline.
        logger.exception("Malformed charge.dispute.created payload")


@djstripe_receiver("charge.dispute.closed")
@with_tenant_schema_from_event
def handle_stripe_dispute_closed(sender, **kwargs):
    """Handle Stripe dispute closure webhook.

    A dispute is a loss only once it closes against the merchant
    (``status == "lost"``): then the money is gone, so it is recorded as one
    CHARGEBACK row on the payment ledger keyed on the dispute id (a
    redelivery adds nothing), the order history gets a red chargeback entry
    and staff are emailed through the same notification as an opened
    dispute. ``payment_status`` does not move and no refund is announced to
    the customer; ``PaymentLedger.record_chargeback`` lowers what staff can
    still refund.

    Any other closing status clears the ``disputed`` flag the created
    handler set (``won``; ``warning_closed``, an inquiry that never became
    a dispute) and leaves a history note, no row.

    Runs inside dj-stripe's webhook atomic, so everything but a malformed
    payload propagates (see ``charge.refunded``).
    """
    logger.debug("Processing charge.dispute.closed webhook")

    try:
        event: Event = kwargs["event"]
        dispute_data = event.data["object"]
        payment_intent_id = dispute_data.get("payment_intent") or ""
        dispute_id = dispute_data["id"]
        dispute_status = dispute_data["status"]
        event_id = event.id

        if not payment_intent_id:
            logger.error(
                "charge.dispute.closed event missing payment_intent: %s",
                event_id,
            )
            return

        with transaction.atomic():
            purchase = _gift_card_purchase_for_intent(payment_intent_id)
            if purchase is not None:
                if dispute_status == "lost":
                    from giftcard.services import GiftCardService

                    GiftCardService.handle_purchase_reversal(purchase)
                return

            order = _locked_order_for_stripe_intent(payment_intent_id)
            if order is None:
                logger.warning(
                    "No order found for closed dispute payment_intent %s "
                    "(dispute=%s)",
                    payment_intent_id,
                    dispute_id,
                )
                return

            if order.metadata and order.metadata.get(
                f"webhook_processed_{event_id}"
            ):
                logger.info(
                    "Webhook %s already processed for order %s, skipping",
                    event_id,
                    order.id,
                )
                return

            chargeback = None
            lost = dispute_status == "lost"
            if lost:
                amount = money_from_minor_units(
                    int(dispute_data["amount"]), dispute_data["currency"]
                )
                charge = PaymentLedger.ensure_charge(
                    order,
                    provider_code=StripePaymentProvider.code,
                    payment_id=payment_intent_id,
                )
                if charge is None:
                    # Raise so Stripe redelivers: a lost dispute with no
                    # ledger row would leave the money refundable.
                    msg = (
                        f"Lost dispute {dispute_id} cannot be recorded: no "
                        f"captured payment for {payment_intent_id}"
                    )
                    raise RuntimeError(msg)
                chargeback = PaymentLedger.record_chargeback(
                    order,
                    charge=charge,
                    amount=amount,
                    reference=dispute_id,
                )
                if chargeback.row is None and order.metadata:
                    # Nothing was left to take: no row, so nothing keeps the
                    # dispute open either.
                    order.metadata.pop("disputed", None)

            if not order.metadata:
                order.metadata = {}
            if not lost:
                # Closed in the merchant's favour, or an inquiry that never
                # became a dispute: nothing is open any more. A lost one
                # keeps the flag: it names the dispute whose CHARGEBACK row
                # closes it (``PaymentLedger.dispute_open``).
                order.metadata.pop("disputed", None)
            order.metadata[f"webhook_processed_{event_id}"] = True
            order.save(update_fields=["metadata"])

        if chargeback is not None:
            # A dispute the ledger already holds (another event for it) is
            # announced once, by the delivery that recorded it.
            announce_chargeback(
                order,
                chargeback,
                dispute_id=dispute_id,
                provider_code=StripePaymentProvider.code,
            )
        elif not lost:
            OrderHistory.log_note(
                order=order,
                note=gettext(
                    "Stripe dispute closed: dispute_id=%(dispute_id)s, "
                    "status=%(status)s"
                )
                % {"dispute_id": dispute_id, "status": dispute_status},
            )

        logger.warning(
            "Stripe dispute closed",
            extra={
                "order_id": order.id,
                "dispute_id": dispute_id,
                "status": dispute_status,
                "event_id": event_id,
            },
        )

    except KeyError, TypeError:
        # Malformed payload only: see charge.refunded above.
        logger.exception("Malformed charge.dispute.closed payload")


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
        settling = payment_status == "paid" and bool(payment_intent_id)
        cart = lock_cart_for_order_id(order_id) if settling else None
        try:
            order = Order.objects.select_for_update().get(id=order_id)
        except Order.DoesNotExist:
            logger.error(
                "Order %s not found for session %s", order_id, session_id
            )
            return

        if order.metadata and order.metadata.get(
            f"webhook_processed_{event_id}"
        ):
            logger.info(
                "Webhook %s already processed for order %s, skipping",
                event_id,
                order.id,
            )
            # An order its session paid may still be unconfirmed: confirm
            # it (a no-op otherwise).
            OrderLifecycleService.confirm(order)
            return

        if not order.metadata:
            order.metadata = {}
        order.metadata[f"webhook_processed_{event_id}"] = True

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

            order.payment_status = PaymentStatus.PENDING
            order.save(update_fields=["payment_status", "metadata"])

            OrderHistory.log_note(
                order=order,
                note=f"Checkout session completed but payment is unpaid: {session_id}",
            )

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

            if order.metadata and order.metadata.get(
                f"webhook_processed_{event_id}"
            ):
                logger.info(
                    "Webhook %s already processed for order %s, skipping",
                    event_id,
                    order.id,
                )
                return

            if order.is_paid:
                return

            if not order.metadata:
                order.metadata = {}
            # The recorded session is the order's live one: an expired
            # session is never written over it. A session that lost a
            # concurrent request, or one that expired before the current
            # one was opened, would otherwise make the next request mint
            # a second payable session (#643).
            order.metadata[f"webhook_processed_{event_id}"] = True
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
