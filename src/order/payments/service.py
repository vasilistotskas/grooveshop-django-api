"""Payment settlement: what a provider's payment event, a poll of the
provider or a courier's cash collection does to its order.

``PaymentSettlementService`` polls the provider, books a succeeded or
failed Stripe PaymentIntent, settles cash on delivery and bank transfers,
records a charge that arrives after a cancel or does not match the order,
and queues the courier shipment once an order is paid. The provider
settlement modules (``stripe_settlement``, ``viva_settlement``) call it
for the parts every provider shares.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import InvalidStatusTransitionError, PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.payments.cart_clear import (
    clear_locked_cart_for_order,
    lock_cart_for_order_id,
)
from order.payments.payment import StripePaymentProvider
from order.payments.payment_binding import (
    SUBJECT_KEY,
    PaymentPurpose,
    binding_mismatch,
    own_purpose,
)
from order.payments.payment_ledger import (
    OFFLINE_TRANSFER_PROVIDER,
    PAYMENT_AMOUNT_TOLERANCE,
    PaymentLedger,
)
from order.signals import (
    order_stripe_payment_polled,
    payment_without_order_found,
)
from pay_way.enum.settlement import PaySettlement
from shipping.interfaces import order_detail_prefetches

if TYPE_CHECKING:
    from cart.models import Cart

logger = logging.getLogger(__name__)

#: The claim that makes the payment-without-order alert once per payment
#: (``PaymentSettlementService.alert_payment_without_order``). Stripe redelivers an
#: event for three days at most; the claim outlives that.
PAYMENT_WITHOUT_ORDER_CLAIM_KEY = "order:payment_without_order:{payment_id}"
PAYMENT_WITHOUT_ORDER_CLAIM_TTL = 7 * 24 * 60 * 60

# Statuses for which a courier shipment is still meaningful. Anything
# else has either not been paid for yet or is already done with its
# voucher; see handle_payment_succeeded.
_SHIPMENT_DISPATCHABLE_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.PENDING,
        OrderStatus.PROCESSING,
    }
)

# What a poll of the provider records for each status it reports
# (``PaymentSettlementService._apply_polled_payment_status``): an open payment's state
# only. A canceled attempt is a failed one, since the order is still open;
# COMPLETED settles through ``handle_payment_succeeded``; a refunded state is
# the ledger's, so a status missing here is never written by a poll.
_POLLED_STATUS_RECORDED: dict[PaymentStatus, PaymentStatus] = {
    PaymentStatus.PENDING: PaymentStatus.PENDING,
    PaymentStatus.PROCESSING: PaymentStatus.PROCESSING,
    PaymentStatus.FAILED: PaymentStatus.FAILED,
    PaymentStatus.CANCELED: PaymentStatus.FAILED,
}


@dataclass(frozen=True, slots=True)
class PaymentEventOutcome:
    """What a provider payment event did to its order.

    ``applied`` is False when the event changed nothing the customer
    should hear about: a stale event against a settled payment, a repeat
    of one already applied, or a charge on a canceled order (booked for a
    manual refund by ``PaymentSettlementService.record_payment_after_cancel``).
    """

    order: Order
    previous_payment_status: str
    applied: bool


class SettleResult(StrEnum):
    """What :meth:`PaymentSettlementService.settle_paid` did with a payment
    a provider reported as made."""

    APPLIED = "applied"
    ALREADY_SETTLED = "already_settled"
    PAYMENT_AFTER_CANCEL = "payment_after_cancel"
    SECOND_PAYMENT = "second_payment"
    STALE = "stale"
    MISMATCH = "mismatch"


SETTLED_BY_PAYMENT: frozenset[SettleResult] = frozenset(
    {SettleResult.APPLIED, SettleResult.ALREADY_SETTLED}
)
"""The results that leave the order paid by the payment reported: the
others recorded the money without paying the order."""


class PaymentSettlementService:
    @classmethod
    def _apply_polled_payment_status(
        cls, order: Order, payment_status_enum: PaymentStatus
    ) -> None:
        """Record where a POLLED payment attempt stands, unless the order
        is settled.

        Polling reports the provider's view of the payment, which is not
        the order's view of the money. A Stripe PaymentIntent stays
        ``succeeded`` after the charge is refunded, so a settled order
        polled by anyone — including a customer opening the order page,
        which reaches this through the read-only ``payment_status``
        action — would be written back to COMPLETED and lose the refund.

        Same rule the webhook handlers already follow: a settled state is
        final, and the row is re-read under lock so a concurrent webhook
        either lands first or is seen.

        A poll records only an open payment's state
        (``_POLLED_STATUS_RECORDED``). A canceled attempt is a FAILED one:
        CANCELED is the payment state of a closed order
        (``Order.settle_unpaid_payment``), and on an open order it is
        settled, so the sweep never closed the order and its stock stayed
        reserved, a later success was ignored as stale, and a retry was the
        only way out (#697). FAILED keeps the order payable and is swept
        after ``ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES``. A refunded state
        is the ledger's to derive from the refunds it booked, so a poll
        never writes one.
        """
        recorded = _POLLED_STATUS_RECORDED.get(payment_status_enum)
        if recorded is None:
            logger.warning(
                "Not recording polled payment status %s for order %s: "
                "a poll records only an open payment's state",
                payment_status_enum,
                order.id,
            )
            return
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            if locked.payment_status in SETTLED_PAYMENT_STATUSES:
                logger.warning(
                    "Ignoring polled payment status %s for order %s: "
                    "payment_status already settled as %s",
                    payment_status_enum,
                    order.id,
                    locked.payment_status,
                )
                order.payment_status = locked.payment_status
                return
            if recorded == locked.payment_status:
                order.payment_status = locked.payment_status
                return
            logger.info(
                "Updating order %s payment status from %s to %s "
                "(provider reports %s)",
                order.id,
                locked.payment_status,
                recorded,
                payment_status_enum,
            )
            locked.payment_status = recorded
            locked.save(update_fields=["payment_status"])
            order.payment_status = recorded

    @classmethod
    def get_payment_status(
        cls,
        order: Order,
        update_order: bool = True,
    ) -> tuple[PaymentStatus, dict[str, Any]]:
        """Ask the provider where the order's payment stands and record it.

        Returns what the provider reported. Raises
        ``PaymentStatusUnavailableError``, having written nothing, when the
        provider could not be asked: the order keeps its state and the
        caller asks again later.
        """
        if not order.payment_id:
            raise PaymentError(_("This order has no payment ID."))

        if not order.pay_way:
            raise PaymentError(
                _("This order has no payment method configured.")
            )

        from order.payments.payment import get_payment_provider

        provider = get_payment_provider(order.pay_way.provider_code)
        payment_status_enum, status_data = provider.get_payment_status(
            payment_id=order.payment_id
        )

        if update_order and payment_status_enum != order.payment_status:
            if payment_status_enum == PaymentStatus.COMPLETED:
                cls.settle_polled_completion(order, status_data)
            else:
                cls._apply_polled_payment_status(order, payment_status_enum)
        if update_order and payment_status_enum == PaymentStatus.COMPLETED:
            # An order paid already may still be unconfirmed: the sight of
            # its payment confirms it (a no-op otherwise).
            OrderLifecycleService.confirm(order)

        return payment_status_enum, status_data

    @classmethod
    def settle_polled_completion(
        cls, order: Order, status_data: dict[str, Any]
    ) -> None:
        """Settle an order the provider reports as paid, through the same
        handler the webhook uses.

        A poll used to write ``COMPLETED`` straight onto the row: no
        amount check, no ledger charge, no status advance and no
        confirmation, and whatever intent the order carried was believed.
        Now only a Stripe intent that no gift-card purchase holds settles,
        and it does so through ``handle_payment_succeeded`` (amount
        compared with the order, charge booked, status advanced), then
        announces exactly as the webhook does
        (``order_stripe_payment_polled``). Any other provider's
        settlement is its own webhook's.
        """
        from giftcard.models import GiftCardPurchase

        if (
            order.pay_way.provider_code != StripePaymentProvider.code
            or GiftCardPurchase.objects.filter(
                payment_id=order.payment_id
            ).exists()
        ):
            logger.info(
                "Not settling order %s from a poll: its payment is settled "
                "by its provider's webhook",
                order.id,
            )
            return
        amount = status_data.get("amount")
        currency = status_data.get("currency")
        if amount is None or not currency:
            return
        outcome = cls.handle_payment_succeeded(
            order.payment_id,
            captured=Money(Decimal(str(amount)), currency),
        )
        order_stripe_payment_polled.send(
            sender=cls, outcome=outcome, payment_intent_id=order.payment_id
        )
        if outcome is not None:
            order.refresh_from_db()

    @classmethod
    @transaction.atomic
    def add_tracking_info(
        cls,
        order: Order,
        tracking_number: str,
        shipping_carrier: str,
        auto_update_status: bool = True,
    ) -> Order:
        order.add_tracking_info(tracking_number, shipping_carrier)

        if not auto_update_status:
            return order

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
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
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
            OrderLifecycleService.update_order_status(
                order, OrderStatus.PROCESSING
            )
            OrderLifecycleService.update_order_status(
                order, OrderStatus.SHIPPED
            )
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

        order.refresh_from_db()
        return order

    @classmethod
    def _dispatch_shipment_creation_task(cls, order: Order) -> None:
        """Enqueue the provider's create-shipment Celery task.

        Routes via :class:`shipping.services.ShippingService`, which
        looks up the carrier adapter from ``order.shipping_provider``
        (FK → ``ShippingProvider`` row → registered adapter). Orders
        without a provider attached silently no-op. Each provider's
        task is idempotent on its shipment row, so duplicate
        dispatches under payment-provider retries are harmless.
        """
        from shipping.services import ShippingService

        ShippingService.dispatch_create_shipment_task(order)

    @classmethod
    @transaction.atomic
    def confirm_offline_payment(
        cls,
        order: Order,
        *,
        amount: Money,
        reference: str,
        confirmed_by: str,
        note: str = "",
    ) -> None:
        """Record that the money of a bank-transfer order (``PaySettlement.
        OFFLINE_TRANSFER``) arrived, on a staff member's word.

        An order's ``payment_status`` is never typed in (the admin form
        shows it read-only, since a form save once marked orders paid with
        no charge behind them), so this is the one door for money that is
        settled off the platform. It is narrow on purpose: only a
        bank-transfer order, only while its payment is PENDING, only for
        exactly what the order costs (a short or over payment is for the
        staff member to resolve first), and only with a reference (the
        bank's transaction id), which is also the ledger's idempotency key
        so one transfer cannot pay two orders. Online providers never come
        through here: their payments are recorded by the provider's own
        confirmed event.

        Written together, under the order lock: the ledger CHARGE, the
        payment status and the history entry saying who confirmed what
        and when. A PENDING order then moves to PROCESSING like any paid
        order (which fires ``order_paid``).
        """
        from order.models.history import OrderHistory

        locked = Order.objects.select_for_update().get(pk=order.pk)
        pay_way = locked.pay_way
        if (
            pay_way is None
            or PaySettlement(pay_way.settlement)
            != PaySettlement.OFFLINE_TRANSFER
        ):
            raise PaymentError(
                _(
                    "Only a bank-transfer order can be confirmed paid by "
                    "hand. Online payments are recorded by the payment "
                    "provider."
                )
            )
        if locked.payment_status != PaymentStatus.PENDING:
            raise PaymentError(_("This order is not waiting for a payment."))
        reference = reference.strip()
        if not reference:
            raise PaymentError(
                _("Give the bank's transaction reference for the transfer.")
            )
        if amount.amount != locked.amount_due.amount:
            raise PaymentError(
                _("The order costs {due}; confirm exactly that amount.").format(
                    due=locked.amount_due
                )
            )
        previous = locked.payment_status
        _row, created = PaymentLedger.record_offline_collection(
            locked,
            amount=amount,
            reference=reference,
            description=f"Confirmed by {confirmed_by}: {note}",
        )
        if not created:
            raise PaymentError(
                _("This transfer reference is already recorded.")
            )
        locked.mark_as_paid(payment_method=OFFLINE_TRANSFER_PROVIDER)
        OrderHistory.log_payment_update(
            order=locked,
            previous_value={"payment_status": previous},
            new_value={
                "payment_status": PaymentStatus.COMPLETED,
                "provider": OFFLINE_TRANSFER_PROVIDER,
                "reference": reference,
                "amount": str(amount.amount),
                "confirmed_by": confirmed_by,
                "note": note,
            },
        )
        order.payment_status = locked.payment_status
        order.payment_method = locked.payment_method
        if locked.status == OrderStatus.PENDING:
            OrderLifecycleService.update_order_status(
                locked, OrderStatus.PROCESSING
            )
            order.status = locked.status

    @classmethod
    @transaction.atomic
    def settle_cod_payment(
        cls, order: Order, *, amount: Money, provider: str, reference: str
    ) -> bool:
        """Mark a cash-on-delivery order paid and record the collection.

        What a courier's COD evidence (ACS payout row, ACS "received
        outside" action, BoxNow ``delivered`` event) does to an order, in
        one place. The payment status and the ``COD_COLLECTION`` ledger row
        are one step: written together under the order lock or not at all,
        so a ledger insert that fails leaves the order PENDING and the next
        attempt (a payout retry) starts over. Written separately, a
        failure in between left the order COMPLETED with no ledger row, and
        that retry then skipped it for already being paid.

        The status is read under the lock, not taken from the caller's
        possibly stale *order*, so two callers racing for one order (the
        nightly payout reconcile and the staff action) settle it once.
        Returns ``True`` only for the call that settled it, and the caller
        then runs what follows a payment (``order_paid``, the auto-advance
        to COMPLETED); ``False`` when the order was not PENDING.
        """
        payment_status = (
            Order.objects.select_for_update()
            .values_list("payment_status", flat=True)
            .get(pk=order.pk)
        )
        if payment_status != PaymentStatus.PENDING:
            return False
        order.mark_as_paid(payment_method=provider)
        PaymentLedger.record_cod_collection(
            order, amount=amount, provider=provider, reference=reference
        )
        return True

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

        Once per payment: a payment met again while the order still waits
        for review (a read-back's next run, a refund of it, a redelivery,
        even after another payment was flagged since) changes nothing and
        emails no one. Another payment is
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
        from order.payments import payment_hold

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
        if known and payment_hold.awaits_payment_review(order):
            order.save(update_fields=["metadata"])
            return
        if not known:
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
        if not cache.add(claim, 1, PAYMENT_WITHOUT_ORDER_CLAIM_TTL):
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
                cache.delete(claim)
            except Exception:
                # The send's error is the one the task retries on.
                logger.exception(
                    "Could not release the payment-without-order claim for %s",
                    payment_id,
                )
            raise

    @staticmethod
    def _bound_order_uuid(metadata: Mapping[str, str] | None) -> UUID | None:
        """The order an intent was created for, when its own metadata (set
        by the server, ``order.payments.payment_binding``) binds it to an
        existing order of this store; ``None`` for any other intent."""
        subject = (metadata or {}).get(SUBJECT_KEY)
        if not subject:
            return None
        try:
            bound = UUID(subject)
        except ValueError:
            return None
        if binding_mismatch(
            metadata, purpose=PaymentPurpose.ORDER, subject=bound
        ):
            return None
        return bound

    @classmethod
    def _order_target_for_stripe_intent(
        cls,
        payment_intent_id: str,
        metadata: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Unlocked lookup of the order row a Stripe PaymentIntent belongs to
        (``pk``, ``user_id``, ``metadata``), so settlement can lock its cart
        BEFORE locking the order row (#839)."""
        row = (
            Order.objects.filter(payment_id=payment_intent_id)
            .values("pk", "user_id", "metadata")
            .first()
        )
        if row is None and (bound := cls._bound_order_uuid(metadata)):
            row = (
                Order.objects.filter(uuid=bound)
                .values("pk", "user_id", "metadata")
                .first()
            )
        return row

    @classmethod
    def settle_paid(
        cls,
        order: Order,
        *,
        provider_code: str,
        payment_method: str,
        payment_id: str,
        captured: Money | None,
        cart: Cart | None,
        history_details: Mapping[str, object],
        metadata: Mapping[str, Any],
        charge_reference: str | None = None,
        ids_ignore_case: bool = False,
    ) -> SettleResult:
        """The one rule for "the provider says *payment_id* was paid for
        *order*", whichever provider and whichever event reported it.

        The caller reads its own event and holds the order row and *cart*
        locks; everything that follows is decided here, in this order:

        1. *captured*, what the provider collected (``None`` when the event
           does not say), goes on the ledger under *charge_reference*
           (default *payment_id*) whatever state the order is in: the money
           has moved. Except in another currency than the order's: the
           ledger holds one currency per order, so that charge is flagged
           for staff and booked nowhere.
        2. The order is already settled by this very payment (a redelivery,
           or a payment read back before its webhook): nothing more.
        3. A charge on a CANCELED order is recorded and escalated, and ships
           nothing (``record_payment_after_cancel``).
        4. A second payment on an order another payment paid is left on the
           ledger; the order keeps its first ``payment_id``.
        5. A refunded or canceled payment status is final: a stale event
           does not un-refund it.
        6. What was collected must be what the order is for, or the order is
           flagged for review and not paid.
        7. Otherwise the order is paid: ``payment_status`` COMPLETED, the
           cart's lines cleared, one payment history row, PENDING advanced
           to PROCESSING without telling the customer (the confirmation is
           their one message), the carrier's shipment requested while a
           delivery is still ahead, and the payment status published.

        *metadata* is written onto the order's metadata before anything
        else and saved with it; *history_details* are the provider's fields
        of the history row. Ids compare without regard to case when
        *ids_ignore_case* (Viva's are GUIDs). The caller confirms the order
        (``OrderLifecycleService.confirm``) after any result.
        """
        from order.models.history import OrderHistory
        from order.payments.payment_events import publish_payment_status

        def same(a: str | None, b: str) -> bool:
            if ids_ignore_case:
                return (a or "").lower() == str(b).lower()
            return a == b

        order.metadata = {**(order.metadata or {}), **metadata}

        expected = order.calculate_order_total_amount()
        if captured is not None and captured.currency != expected.currency:
            # The ledger holds one currency per order, so this money is never
            # booked: the order is flagged for staff, who refund it from the
            # provider's dashboard.
            cls.flag_payment_mismatch(
                order,
                payment_id=payment_id,
                provider=provider_code,
                observed=captured,
                expected=expected,
                unbooked=True,
            )
            publish_payment_status(order)
            return SettleResult.MISMATCH

        if captured is not None:
            PaymentLedger.record_charge(
                order,
                amount=captured,
                provider=provider_code,
                reference=charge_reference or payment_id,
            )

        if order.payment_status == PaymentStatus.COMPLETED and same(
            order.payment_id, payment_id
        ):
            logger.info(
                "Payment %s already settled order %s", payment_id, order.id
            )
            order.save(update_fields=["metadata"])
            return SettleResult.ALREADY_SETTLED

        if cls.is_payment_after_cancel(order):
            cls.record_payment_after_cancel(
                order, payment_id=payment_id, payment_method=payment_method
            )
            publish_payment_status(order)
            return SettleResult.PAYMENT_AFTER_CANCEL

        if (
            order.payment_status == PaymentStatus.COMPLETED
            and order.payment_id
            and not same(order.payment_id, payment_id)
        ):
            logger.error(
                "Payment %s is a second payment on order %s, already paid "
                "by %s: recorded in the ledger, order left as it is",
                payment_id,
                order.id,
                order.payment_id,
            )
            order.save(update_fields=["metadata"])
            return SettleResult.SECOND_PAYMENT

        if order.payment_status in (
            SETTLED_PAYMENT_STATUSES - {PaymentStatus.COMPLETED}
        ):
            logger.warning(
                "Ignoring a payment event for order %s: payment_status "
                "already %s",
                order.id,
                order.payment_status,
            )
            order.save(update_fields=["metadata"])
            return SettleResult.STALE

        if (
            captured is not None
            and abs(captured.amount - expected.amount)
            > PAYMENT_AMOUNT_TOLERANCE
        ):
            cls.flag_payment_mismatch(
                order,
                payment_id=payment_id,
                provider=provider_code,
                observed=captured,
                expected=expected,
            )
            publish_payment_status(order)
            return SettleResult.MISMATCH

        previous = order.payment_status
        order.mark_as_paid(payment_id=payment_id, payment_method=payment_method)
        order.save(update_fields=["metadata"])
        if previous != PaymentStatus.COMPLETED:
            clear_locked_cart_for_order(order, cart)

        OrderHistory.log_payment_update(
            order=order,
            previous_value={"payment_status": previous},
            new_value={
                "payment_status": PaymentStatus.COMPLETED,
                **history_details,
            },
        )

        if order.status == OrderStatus.PENDING:
            OrderLifecycleService.update_order_status(
                order, OrderStatus.PROCESSING, silent_for_customer=True
            )

        if order.status in _SHIPMENT_DISPATCHABLE_STATUSES:
            cls._dispatch_shipment_creation_task(order)
        else:
            logger.info(
                "Not dispatching shipment creation for order %s: status is "
                "%s, which has no delivery ahead of it",
                order.id,
                order.status,
            )

        publish_payment_status(order)
        logger.info("Order %s marked as paid by %s", order.id, payment_id)
        return SettleResult.APPLIED

    @classmethod
    @transaction.atomic
    def handle_payment_succeeded(
        cls,
        payment_intent_id: str,
        *,
        captured: Money,
        metadata: Mapping[str, str] | None = None,
    ) -> PaymentEventOutcome | None:
        """Book a succeeded Stripe PaymentIntent.

        *captured* is what Stripe collected (``amount_received``). It goes
        into the payment ledger whatever state the order is in, because
        the money has moved either way; the order's own status then
        follows the guards below.

        The order is the one whose ``payment_id`` is the intent. An intent
        the order does not point at (a hosted Checkout Session's intent,
        whose ``checkout.session.completed`` has not been booked yet, or
        an older payment the order has since replaced) is found by what
        the server wrote on it, *metadata*: it must bind the intent to an
        existing order (``PaymentPurpose.ORDER``) of this store, checked
        by ``binding_mismatch``.

        Locks the order's cart BEFORE the order row (same lock order as
        checkout) and clears the order's lines from it inside this
        transaction when transitioning the order to paid (#839). A caller
        that already holds the cart (the webhook) loses nothing: locking a
        row twice in one transaction is free.
        """
        # Acquire a row lock and hydrate related objects in one query.
        # ``for_detail()`` adds COUNT/SUM annotations which Postgres
        # rejects under FOR UPDATE (aggregate in locked query). We
        # replicate the select_related/prefetch_related chains from
        # for_detail() manually, skipping with_counts() / with_total_amounts().
        from django.db.models import Prefetch

        from order.models.history import OrderHistory

        # ``of=("self",)`` restricts the row lock to the Order table.
        # Without it Postgres rejects the query with ``FOR UPDATE cannot
        # be applied to the nullable side of an outer join`` because
        # several of the FKs on Order are nullable (user, pay_way,
        # country, region, shipping_provider) and ``select_related``
        # joins them with LEFT OUTER JOIN.
        orders = (
            Order.objects.select_for_update(of=("self",))
            .select_related(
                "user",
                "pay_way",
                "country",
                "region",
                "shipping_provider",
            )
            .prefetch_related(
                "items__product__translations",
                "items__product__images__translations",
                Prefetch(
                    "history",
                    queryset=OrderHistory.objects.select_related(
                        "user"
                    ).order_by("created_at"),
                ),
                *order_detail_prefetches(),
                "invoice",
            )
        )
        target = cls._order_target_for_stripe_intent(
            payment_intent_id, metadata
        )
        if target is None:
            logger.error(
                "Order not found for payment_intent: %s", payment_intent_id
            )
            cls.report_payment_without_order(
                payment_intent_id, captured=captured, metadata=metadata
            )
            return None
        locked_cart = lock_cart_for_order_id(target["pk"])
        order = orders.filter(pk=target["pk"]).first()
        if order is None:
            logger.error(
                "Order not found for payment_intent: %s", payment_intent_id
            )
            cls.report_payment_without_order(
                payment_intent_id, captured=captured, metadata=metadata
            )
            return None

        previous = order.payment_status
        result = cls.settle_paid(
            order,
            provider_code=StripePaymentProvider.code,
            payment_method="stripe",
            payment_id=payment_intent_id,
            captured=captured,
            cart=locked_cart,
            history_details={"payment_id": payment_intent_id},
            metadata={},
        )
        return PaymentEventOutcome(
            order, previous, applied=result is SettleResult.APPLIED
        )

    @classmethod
    @transaction.atomic
    def handle_payment_failed(
        cls, payment_intent_id: str
    ) -> PaymentEventOutcome | None:
        from order.payments.payment_events import publish_payment_status

        # ``of=("self",)`` — see ``handle_payment_succeeded`` for why.
        order = (
            Order.objects.select_for_update(of=("self",))
            .select_related(
                "user",
                "pay_way",
                "country",
                "region",
                "shipping_provider",
            )
            .filter(payment_id=payment_intent_id)
            .first()
        )
        if order is None:
            logger.error(
                "Order not found for payment_intent: %s", payment_intent_id
            )
            return None

        # Guard: a stale or out-of-order "payment failed" event must not
        # overwrite a financially settled state.  Stripe does NOT guarantee
        # event delivery order, so a delayed payment_intent.payment_failed
        # could arrive after charge.refunded already moved the order to
        # REFUNDED.  FAILED is only written from non-settled states.
        previous = order.payment_status
        if previous in SETTLED_PAYMENT_STATUSES:
            logger.warning(
                "Ignoring stale payment_failed for order %s: "
                "payment_status already %s",
                order.id,
                order.payment_status,
            )
            return PaymentEventOutcome(order, previous, applied=False)

        order.payment_status = PaymentStatus.FAILED
        order.save(update_fields=["payment_status"])

        publish_payment_status(order)
        logger.info("Order %s payment marked as failed", order.id)
        return PaymentEventOutcome(
            order, previous, applied=previous != PaymentStatus.FAILED
        )
