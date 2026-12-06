"""Payment review: the charges a person must resolve.

``PaymentReviewService`` records a charge that arrives after a cancel or
does not match its order, and pages staff about a charge no order carries.
Each ends in an ``ops.payment_*`` mail. ``PaymentSettlementService`` and the
provider settlement modules call it for the parts every provider shares.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from django.core import cache as django_cache
from django.utils import timezone
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from order.payments.payment import StripePaymentProvider
from order.payments.payment_binding import own_purpose
from order.signals import payment_without_order_found

logger = logging.getLogger(__name__)

#: The claim that makes the payment-without-order alert once per payment
#: (``PaymentReviewService.alert_payment_without_order``). Stripe redelivers an
#: event for three days at most; the claim outlives that.
PAYMENT_WITHOUT_ORDER_CLAIM_KEY = "order:payment_without_order:{payment_id}"
PAYMENT_WITHOUT_ORDER_CLAIM_TTL = 7 * 24 * 60 * 60


class PaymentReviewService:
    @staticmethod
    def is_payment_after_cancel(order: Order) -> bool:
        """True when a confirmed charge lands on a CANCELED order.

        Checked BEFORE the settled-state guard of every payment-success
        handler. A canceled order carries a settled ``payment_status``
        (``Order.save`` settles an unpaid one to CANCELED), so behind that
        guard a genuine charge was dropped with a WARNING — money taken,
        order dead, nobody told. A REFUNDED / PARTIALLY_REFUNDED order is
        excluded: there the money already went back, and a success event
        is a stale redelivery the guard must keep ignoring.
        """
        return (
            order.status == OrderStatus.CANCELED
            and order.payment_status
            not in (
                PaymentStatus.REFUNDED,
                PaymentStatus.PARTIALLY_REFUNDED,
            )
        )

    @classmethod
    def record_payment_after_cancel(
        cls, order: Order, *, payment_id: str, payment_method: str
    ) -> None:
        """Book a charge that arrived for a CANCELED order and page staff.

        The money is recorded as received (``mark_as_paid``), which is
        what lets ``refund_order`` act on the order — it refuses one that
        ``is_paid`` says is unpaid. The order stays CANCELED and no courier
        shipment is dispatched (G0281). ``metadata["payment_after_cancel"]``
        is the reconciliation record, an ERROR log the monitored channel,
        an ops email the prompt, and an ``OrderHistory`` note the trace on
        the order page. Idempotent per ``payment_id``: a redelivered event
        neither re-books nor re-alerts.

        Called with the order row locked by the payment handler.
        """
        from emails.send import send_email
        from order.emails import PaymentAfterCancel
        from order.models.history import OrderHistory

        recorded = (order.metadata or {}).get("payment_after_cancel") or {}
        if recorded.get("payment_id") == payment_id:
            logger.info(
                "Payment %s for CANCELED order %s already recorded",
                payment_id,
                order.id,
            )
            return

        order.mark_as_paid(payment_id=payment_id, payment_method=payment_method)
        if not order.metadata:
            order.metadata = {}
        order.metadata["payment_after_cancel"] = {
            "payment_id": payment_id,
            "payment_method": payment_method,
            "recorded_at": timezone.now().isoformat(),
        }
        order.save(update_fields=["metadata"])
        logger.error(
            "Payment %s (%s) received for CANCELED order %s — manual refund "
            "required; NOT dispatching shipment creation",
            payment_id,
            payment_method,
            order.id,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"Payment {payment_id} ({payment_method}) arrived after the "
                "order was canceled. The order stays canceled and nothing "
                "ships — refund the customer."
            ),
        )
        try:
            send_email(
                "ops.payment_after_cancel",
                PaymentAfterCancel(
                    order_id=order.id,
                    payment_id=payment_id,
                    payment_method=payment_method,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the payment-after-cancel alert for order %s",
                order.id,
            )

    @classmethod
    def flag_payment_mismatch(
        cls,
        order: Order,
        *,
        payment_id: str,
        provider: str,
        observed: object,
        expected: object,
        unbooked: bool = False,
    ) -> None:
        """Record a confirmed charge that does not match the order, and
        page staff. The order is NOT marked paid.

        *unbooked* says the ledger was not given this payment (another
        currency, an amount the provider would not state): its id is kept
        in ``UNBOOKED_PAYMENTS_KEY``, so the provider's later refund or
        dispute events about it are told from those of a payment the ledger
        has simply not seen yet, even when a later payment's flag replaces
        this one's.

        The money HAS left the customer (the provider confirmed it), so the
        flag also keeps ``auto_cancel_stuck_pending_orders`` from closing
        the order with ``refund_payment=False``; a human reconciles it.
        Called with the order row locked by the payment handler.

        Once per payment, for good: a payment met again (a read-back's next
        run, a refund of it, a redelivery, the same charge reported by a
        second event, even after another payment was flagged or the order
        was decided) changes nothing and emails no one. Another payment is
        news, and flags it again. Either way the order's ``metadata`` is
        saved, with what the caller wrote on it.
        """
        from emails.send import send_email
        from order.emails import PaymentMismatch
        from order.models.history import OrderHistory
        from order.models.order import (
            AMOUNT_MISMATCH_FLAG,
            MISMATCH_ALERTED_PAYMENTS_KEY,
            UNBOOKED_PAYMENTS_KEY,
        )

        if unbooked:
            if not order.metadata:
                order.metadata = {}
            ids = order.metadata.setdefault(UNBOOKED_PAYMENTS_KEY, [])
            if str(payment_id).lower() not in {str(i).lower() for i in ids}:
                ids.append(str(payment_id))

        if not order.metadata:
            order.metadata = {}
        alerted = order.metadata.setdefault(MISMATCH_ALERTED_PAYMENTS_KEY, [])
        known = str(payment_id).lower() in {str(i).lower() for i in alerted}
        if known:
            order.save(update_fields=["metadata"])
            return
        alerted.append(str(payment_id))

        order.metadata[AMOUNT_MISMATCH_FLAG] = {
            "transaction_id": str(payment_id),
            "provider": provider,
            "verified_amount": str(observed),
            "expected_amount": str(expected),
            "observed_at": timezone.now().isoformat(),
        }
        order.save(update_fields=["metadata"])
        logger.error(
            "%s payment %s collected %s but order %s is for %s — NOT "
            "marking it paid",
            provider,
            payment_id,
            observed,
            order.id,
            expected,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"{provider} payment {payment_id} collected {observed} but "
                f"the order is for {expected}. It was not marked paid: "
                "reconcile it with the customer."
            ),
        )
        try:
            send_email(
                "ops.payment_mismatch",
                PaymentMismatch(
                    order_id=order.id,
                    payment_id=str(payment_id),
                    provider=provider,
                    observed=observed,
                    expected=expected,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the payment-mismatch alert for order %s",
                order.id,
            )

    @classmethod
    def report_payment_without_order(
        cls,
        payment_id: str,
        *,
        captured: Money,
        metadata: Mapping[str, str] | None,
    ) -> None:
        """Queue the alert about a succeeded intent no order carries.

        Only the store's own payments alert: an intent whose server-set
        metadata binds it to this tenant (``own_purpose``). Any other
        (a Payment Link, a Stripe Invoice, Terminal, a charge made in the
        Stripe dashboard) is logged at WARNING and nothing more.

        The mail is sent by ``order.tasks.alert_payment_without_order_task``,
        queued after the webhook's transaction commits (a rolled-back
        webhook queues nothing) and retried when the mail is. The
        services import no task, so the receiver of
        ``payment_without_order_found`` queues it. Every intent of ours is
        opened for an order that already exists, or for a gift-card
        purchase, so one no order carries is alerted at once.
        """
        if own_purpose(metadata) is None:
            logger.warning(
                "Payment %s is not bound to this store's orders: no alert",
                payment_id,
            )
            return
        payment_without_order_found.send(
            sender=cls,
            payment_id=payment_id,
            captured=captured,
        )

    @classmethod
    def alert_payment_without_order(
        cls, payment_id: str, *, captured: Money
    ) -> None:
        """Page staff once about a confirmed Stripe payment no order
        carries: the customer was charged for nothing that will ship.

        Once per payment: the claim on ``payment_id`` is taken before the
        send (``cache.add`` is atomic), so a repeat of the task alerts
        once. A send that fails gives the claim back and raises, so the
        task's retry sends. Run by the task, never inside a webhook.
        """
        from emails.send import send_email
        from order.emails import PaymentWithoutOrder

        claim = PAYMENT_WITHOUT_ORDER_CLAIM_KEY.format(payment_id=payment_id)
        if not django_cache.cache.add(
            claim, 1, PAYMENT_WITHOUT_ORDER_CLAIM_TTL
        ):
            return
        try:
            send_email(
                "ops.payment_without_order",
                PaymentWithoutOrder(
                    payment_id=payment_id,
                    provider=StripePaymentProvider.code,
                    amount=captured,
                ),
            )
        except BaseException:
            try:
                django_cache.cache.delete(claim)
            except Exception:
                # The send's error is the one the task retries on.
                logger.exception(
                    "Could not release the payment-without-order claim for %s",
                    payment_id,
                )
            raise
