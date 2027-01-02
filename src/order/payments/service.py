"""Payment settlement: what a provider's payment event does to its order.

``PaymentSettlementService`` books a succeeded or failed Stripe
PaymentIntent and settles any provider's paid event through one rule
(``settle_paid``), which queues the courier shipment once an order is paid.
The provider settlement modules (``stripe_settlement``, ``viva_settlement``)
call it for the parts every provider shares. Polling the provider lives in
``payment_poll``, cash and bank-transfer settlement in
``offline_settlement``, and the charges staff must resolve in
``payment_review``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from djmoney.money import Money

from cart.models import Cart
from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import (
    CART_LINES_TAKEN_KEY,
    PAYMENT_SUBMITTED_KEY,
    Order,
)
from order.payments.cart_clear import (
    clear_locked_cart_for_order,
    lock_cart_for_order_id,
)
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_binding import (
    SUBJECT_KEY,
    PaymentPurpose,
    binding_mismatch,
)
from order.payments.payment_events import publish_payment_status
from order.payments.payment_ledger import (
    PAYMENT_AMOUNT_TOLERANCE,
)
from order.payments.payment_review import PaymentReviewService
from order.payments.stripe_provider import StripePaymentProvider
from shipping.interfaces import order_detail_prefetches
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

# Statuses for which a courier shipment is still meaningful. Anything
# else has either not been paid for yet or is already done with its
# voucher; see handle_payment_succeeded.
_SHIPMENT_DISPATCHABLE_STATUSES: frozenset[str] = frozenset(
    {
        OrderStatus.PENDING,
        OrderStatus.PROCESSING,
    }
)


@dataclass(frozen=True, slots=True)
class PaymentEventOutcome:
    """What a provider payment event did to its order.

    ``applied`` is False when the event changed nothing the customer
    should hear about: a stale event against a settled payment, a repeat
    of one already applied, or a charge on a canceled order (booked for a
    manual refund by ``PaymentReviewService.record_payment_after_cancel``).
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


class PaymentSettlementService:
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
    def order_target_for_stripe_intent(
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
        7. Otherwise the order is paid (``LedgerEntries.mark_paid``), the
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
            PaymentReviewService.flag_payment_mismatch(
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
            LedgerEntries.record_charge(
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

        if PaymentReviewService.is_payment_after_cancel(order):
            PaymentReviewService.record_payment_after_cancel(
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
            PaymentReviewService.flag_payment_mismatch(
                order,
                payment_id=payment_id,
                provider=provider_code,
                observed=captured,
                expected=expected,
            )
            publish_payment_status(order)
            return SettleResult.MISMATCH

        previous = order.payment_status
        LedgerEntries.mark_paid(
            order, payment_id=payment_id, payment_method=payment_method
        )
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
            ShippingService.dispatch_create_shipment_task(order)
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
                "receipts",
            )
        )
        target = cls.order_target_for_stripe_intent(payment_intent_id, metadata)
        if target is None:
            logger.error(
                "Order not found for payment_intent: %s", payment_intent_id
            )
            PaymentReviewService.report_payment_without_order(
                payment_intent_id, captured=captured, metadata=metadata
            )
            return None
        locked_cart = lock_cart_for_order_id(target["pk"])
        order = orders.filter(pk=target["pk"]).first()
        if order is None:
            logger.error(
                "Order not found for payment_intent: %s", payment_intent_id
            )
            PaymentReviewService.report_payment_without_order(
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
    def note_payment_submitted(
        cls, order_id: int, *, session_id: str | None
    ) -> None:
        """:meth:`record_payment_submitted` for the Checkout Session
        *session_id* read back from the provider: locks the cart, then the
        order, and leaves an order that was paid or closed meanwhile as it
        is."""
        cart = lock_cart_for_order_id(order_id)
        order = Order.objects.select_for_update().get(pk=order_id)
        if (
            order.status == OrderStatus.PENDING
            and order.payment_status not in SETTLED_PAYMENT_STATUSES
        ):
            cls.record_payment_submitted(order, cart, session_id=session_id)

    @staticmethod
    def record_payment_submitted(
        order: Order, cart: Cart | None, *, session_id: str | None
    ) -> bool:
        """The buyer of the unpaid *order* submitted, in the Checkout
        Session *session_id*, a payment that takes days to land or fail (a
        bank debit: only Stripe has them). Both rows are locked, the cart
        first (``lock_cart_for_order_id``).

        Only while the order still holds that session: a late answer about
        an older one says nothing of the link opened since, which can still
        be paid. Nor does one about an order that staff gave another pay way
        (``order.lifecycle.pay_way_change``), which ended the session first.
        Returns whether the order's own session was meant.

        The order stays PENDING: its webhook settles it, and the sweep
        reads it until then and cancels it if the payment fails. Its lines
        leave the cart now, since the shopper is done with them, and the
        next checkout of the cart leaves the order alone
        (``unpaid_orders.left_alone``). Recording it again changes nothing.
        """
        held = StripePaymentProvider.recorded_checkout_session(order.metadata)
        if (
            held is None
            or held != session_id
            or (
                order.pay_way is not None
                and not StripePaymentProvider.takes_payment_of(order)
            )
        ):
            logger.info(
                "Checkout session %s of order %s is not its current one: "
                "its slow payment is not recorded",
                session_id,
                order.id,
            )
            return False
        if PAYMENT_SUBMITTED_KEY in order.metadata:
            return True
        clear_locked_cart_for_order(order, cart)
        order.metadata[CART_LINES_TAKEN_KEY] = True
        order.metadata[PAYMENT_SUBMITTED_KEY] = {
            "session_id": session_id,
            "submitted_at": timezone.now().isoformat(),
        }
        order.save(update_fields=["metadata"])
        OrderHistory.log_note(
            order=order,
            note=(
                "The customer submitted a payment that takes days to be "
                "confirmed. The order is kept until it is paid or fails."
            ),
        )
        return True

    @classmethod
    @transaction.atomic
    def handle_payment_failed(
        cls, payment_intent_id: str
    ) -> PaymentEventOutcome | None:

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
            logger.info(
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
