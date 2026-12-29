"""Stripe refund receivers: a charge refunded, a refund made, a refund failed."""

import logging

from django.db import transaction
from django.utils import translation
from djstripe.event_handlers import djstripe_receiver
from djstripe.models import Event

from emails import send
from giftcard.services import GiftCardService
from giftcard.withdrawals import GiftCardWithdrawalService
from loyalty.reversals import (
    describe_taken_back_points,
    points_taken_back_for_order,
)
from order.emails.ops import RefundFailed
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    PaymentStatus,
)
from order.models.history import OrderHistory
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.provider import money_from_minor_units
from order.payments.stripe_provider import StripePaymentProvider
from order.refunds.booking import RefundBooking
from order.webhooks.stripe.lookup import (
    _gift_card_purchase_for_intent,
    _locked_order_for_stripe_intent,
)
from order.webhooks.stripe_tenant import with_tenant_schema_from_event
from order.webhooks.unbooked_payment import (
    note_event_for_unbooked_payment,
    payment_left_unbooked,
)
from order.withdrawals.service import WithdrawalService

logger = logging.getLogger(__name__)


def _record_gift_card_refunds(payment_intent_id: str) -> bool:
    """Bring the gift card purchase paid by this intent in line with its
    refunds as Stripe holds them now; ``False`` when it paid for none. Read
    under the purchase's lock, so an older answer never overwrites a newer
    one. A Stripe error propagates, so Stripe redelivers the event."""
    with transaction.atomic():
        purchase = _gift_card_purchase_for_intent(payment_intent_id)
        if purchase is None:
            return False
        statement = GiftCardWithdrawalService.standing(purchase)
        refunded, since = StripePaymentProvider().refunded_total(
            payment_intent_id,
            since=None if statement is None else statement.submitted_at,
        )
        GiftCardService.record_provider_refunds(
            purchase, refunded=refunded, since=since
        )
    return True


@djstripe_receiver("charge.refunded")
@with_tenant_schema_from_event
def handle_stripe_charge_refunded(sender, **kwargs):
    """Handle Stripe ``charge.refunded`` for a gift card PURCHASE.

    The event names no refund id, so it is not enough to book a refund on an
    order's ledger, which is keyed on it: an order's refunds are booked from
    the refund events (:func:`handle_stripe_refund_made`), one row per refund
    id, the key every other path books under.
    """
    logger.debug("Processing charge.refunded webhook")

    try:
        event: Event = kwargs["event"]
        charge = event.data["object"]
        payment_intent_id = charge.get("payment_intent") or ""
        if not payment_intent_id:
            return
        _record_gift_card_refunds(payment_intent_id)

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
    matches it (``RefundBooking.book_refund``).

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
        # A gift card purchase's too: one that needed the buyer's action is
        # not counted yet when ``charge.refunded`` is read.
        if _record_gift_card_refunds(payment_intent_id):
            return
        refunded = money_from_minor_units(
            int(refund["amount"]), refund["currency"]
        )

        with transaction.atomic():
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
            if charge is None and payment_left_unbooked(
                order, payment_intent_id
            ):
                note_event_for_unbooked_payment(
                    order, payment_intent_id, "Stripe refund", refund_id
                )
                return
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
            refund_row, created = RefundBooking.book_refund(
                order,
                charge=charge,
                amount=refunded,
                reference=refund_id,
                attempt=attempt,
                match_attempt=not key,
            )
            if not created:
                return

        RefundBooking.announce_reported_refund(
            order,
            previous_payment_status=previous_payment_status,
            amount=refunded,
            refund_row=refund_row,
            details={
                "amount_refunded": str(refunded.amount),
                "is_full_refund": order.payment_status
                == PaymentStatus.REFUNDED,
            },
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
    When the earlier refund had already taken back earned loyalty points or
    referral rewards for the order, the note and email also list what was
    taken back from the ledger so staff can grant them again by hand if the
    refund is not repeated.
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
        if _record_gift_card_refunds(payment_intent_id):
            return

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
                if order is not None and payment_left_unbooked(
                    order, payment_intent_id
                ):
                    note_event_for_unbooked_payment(
                        order, payment_intent_id, "Stripe refund", refund_id
                    )
                return

            previous_payment_status = order.payment_status
            try:
                _row, created = RefundBooking.book_refund_reversal(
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
            # A statement it leaves unpaid takes a refund again.
            WithdrawalService.recheck_after_commit(order.pk)

        OrderHistory.log_payment_update(
            order=order,
            previous_value={"payment_status": str(previous_payment_status)},
            new_value={
                "payment_status": str(order.payment_status),
                "refund_failed": refund_id,
                "amount": str(failed.amount),
            },
        )
        points_taken_back = points_taken_back_for_order(order)
        note = (
            f"Stripe reported refund {refund_id} of {failed} FAILED "
            f"({reason}): the money was not paid back to the customer and "
            "counts as held again. The customer was told it was refunded; "
            "pay them back another way or refund again once the cause is "
            "cleared. Gift-card credit and points released for it stay."
        )
        with translation.override("en"):
            points_note = describe_taken_back_points(points_taken_back)
        if points_note:
            note = f"{note} {points_note}"
        OrderHistory.log_note(order=order, note=note)
        try:
            send.send_email(
                "ops.refund_failed",
                RefundFailed(
                    order_id=order.id,
                    provider="Stripe",
                    refund_id=refund_id,
                    amount=failed,
                    reason=reason,
                    points_taken_back=points_taken_back,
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
