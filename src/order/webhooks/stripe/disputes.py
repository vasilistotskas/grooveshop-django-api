"""Stripe dispute receivers: created and closed."""

import logging

from django.db import transaction
from django.utils.translation import gettext
from djstripe.event_handlers import djstripe_receiver
from djstripe.models import Event

from giftcard.services import GiftCardService
from order.models.history import OrderHistory
from order.payments.disputes import announce_chargeback
from order.payments.ledger_entries import LedgerEntries
from order.payments.provider import money_from_minor_units
from order.payments.stripe_provider import StripePaymentProvider
from order.tasks.email import (
    send_dispute_notification_email,
)
from order.webhooks.idempotency import already_processed, mark_processed
from order.webhooks.stripe.lookup import (
    _gift_card_purchase_for_intent,
    _locked_order_for_stripe_intent,
)
from order.webhooks.stripe_tenant import with_tenant_schema_from_event
from order.webhooks.unbooked_payment import (
    note_event_for_unbooked_payment,
    payment_left_unbooked,
)
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)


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
                GiftCardService.open_dispute(purchase, dispute_id)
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

            if already_processed(order, event_id):
                return

            # Flag the order for staff review. Do NOT change order
            # status — refund/acceptance is a manual decision.
            if not order.metadata:
                order.metadata = {}
            order.metadata["disputed"] = True
            order.metadata["dispute_id"] = dispute_id
            order.metadata["dispute_reason"] = reason
            order.metadata["dispute_status"] = dispute_data.get("status", "")
            mark_processed(order, event_id)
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

        tenant_celery.dispatch_on_commit(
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
    the customer; ``LedgerEntries.record_chargeback`` lowers what staff can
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
                    GiftCardService.lose_dispute(purchase, dispute_id)
                else:
                    GiftCardService.win_dispute(purchase, dispute_id)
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

            if already_processed(order, event_id):
                return

            chargeback = None
            lost = dispute_status == "lost"
            if lost:
                amount = money_from_minor_units(
                    int(dispute_data["amount"]), dispute_data["currency"]
                )
                if payment_left_unbooked(order, payment_intent_id):
                    note_event_for_unbooked_payment(
                        order, payment_intent_id, "Stripe dispute", dispute_id
                    )
                    return
                charge = LedgerEntries.ensure_charge(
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
                chargeback = LedgerEntries.record_chargeback(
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
            mark_processed(order, event_id)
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
