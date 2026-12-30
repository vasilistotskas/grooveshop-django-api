"""An order's status after it is created: the status machine, its
confirmation, its completion, and the order lookups.

``OrderLifecycleService.update_order_status`` is the one way an order
changes status, but for a cancel, which is
``order.lifecycle.cancel.OrderCancellation.cancel_order``.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from order.enum.attribution import OrderSourceType
from order.enum.status import OrderStatus
from order.exceptions import (
    InvalidStatusTransitionError,
    RefundOutstandingError,
)
from order.lifecycle.confirmation import (
    due_for_confirmation,
    payment_went_through,
)
from order.models.order import (
    Order,
    status_update_reservation_key,
)
from order.payments.payment_ledger import PaymentLedger
from order.signals import (
    order_confirmed,
)

logger = logging.getLogger(__name__)

#: The statuses an order may move to from each status; any other move is
#: refused with ``InvalidStatusTransitionError``.
ALLOWED_TRANSITIONS = {
    OrderStatus.PENDING: [OrderStatus.PROCESSING],
    OrderStatus.PROCESSING: [OrderStatus.SHIPPED],
    OrderStatus.SHIPPED: [
        OrderStatus.DELIVERED,
        OrderStatus.RETURNED,
    ],
    OrderStatus.DELIVERED: [
        OrderStatus.COMPLETED,
        OrderStatus.RETURNED,
    ],
    OrderStatus.CANCELED: [],
    OrderStatus.COMPLETED: [],
    OrderStatus.RETURNED: [OrderStatus.REFUNDED],
    OrderStatus.REFUNDED: [],
}


class OrderLifecycleService:
    @classmethod
    def get_order_by_id(cls, order_id: int) -> Order:
        """Get order by ID with optimized queryset."""
        return Order.objects.for_detail().get(id=order_id)

    @classmethod
    def get_order_by_uuid(cls, uuid: str) -> Order:
        """Get order by UUID with optimized queryset."""
        return Order.objects.for_detail().get(uuid=uuid)

    @classmethod
    def get_agent_order_by_uuid(cls, uuid: str) -> Order:
        """Get an order an AI agent placed, by UUID."""
        return Order.objects.for_detail().get(
            uuid=uuid, attribution__source_type=OrderSourceType.AGENT
        )

    @classmethod
    @transaction.atomic
    def update_order_status(
        cls,
        order: Order,
        new_status: str,
        *,
        silent_for_customer: bool = False,
    ) -> Order:
        """Validate + apply a status transition.

        ``silent_for_customer=True`` pre-stamps the suppression flags
        (see ``suppress_customer_status_notifications``) so the
        customer email/WS toast for THIS transition is skipped while
        history, signals and internal state still flow. Used by chained
        transitions — e.g. the carrier bridge that walks PROCESSING →
        SHIPPED → RETURNED must not tell the customer "your order is on
        the way" moments before the return notification.

        CANCELED is not a transition of this table: a cancel releases
        stock, settles or refunds the payment and records why, and
        :meth:`OrderCancellation.cancel_order` is the one path that does. Asking for it
        here raises ``InvalidStatusTransitionError``.
        """
        if not new_status:
            raise ValueError("New status cannot be empty")

        # Lock + re-read the CURRENT status so concurrent transitions
        # serialize and validate against the committed row, not the
        # caller's stale snapshot (G0285). Read into the caller's object, so
        # callers that read ``order`` after this (rather than the returned
        # instance) stay consistent, and through ``refresh_from_db``: a
        # status set by hand would be announced as this order's change. The
        # payment's state too: a return closes an unpaid order
        # (``Order.settle_unpaid_payment``), and the money may just have come.
        order.refresh_from_db(
            fields=["status", "payment_status"],
            from_queryset=Order.objects.select_for_update(),
        )

        if order.status == new_status:
            logger.info("Order %s status is already %s", order.id, new_status)
            return order

        if new_status not in ALLOWED_TRANSITIONS.get(order.status, []):
            logger.warning(
                "Invalid status transition for order %s: from %s to %s",
                order.id,
                order.status,
                new_status,
            )
            raise InvalidStatusTransitionError(
                current_status=order.status,
                new_status=new_status,
                allowed=[
                    str(s) for s in ALLOWED_TRANSITIONS.get(order.status, [])
                ],
            )

        # REFUNDED says the customer was paid back, and the loyalty
        # reversal and the status email follow the status: not while the
        # ledger still holds money that can be refunded.
        if new_status == OrderStatus.REFUNDED and PaymentLedger.refund_open(
            order
        ):
            raise RefundOutstandingError(PaymentLedger.outstanding(order))

        old_status = order.status

        if silent_for_customer:
            cls.suppress_customer_status_notifications(order, new_status)

        order.status = new_status
        order.status_updated_at = timezone.now()
        order.save(update_fields=["status", "status_updated_at"])

        # Note: order_status_changed signal is sent automatically by
        # handle_order_post_save when the status changes.

        logger.info(
            "Order %s status updated from %s to %s",
            order.id,
            old_status,
            new_status,
        )

        return order

    @classmethod
    def confirm(cls, order: Order) -> bool:
        """Confirm *order*, once, when it is due, and send
        ``order_confirmed``.

        The one way an order is announced: its receiver
        (``order.signals.handlers.handle_order_confirmed``) sends the
        customer's confirmation email, the staff "New order" email and one
        in-app note, and the recommendation engine records what the order
        bought from its suggestions.

        An order is due when nothing is left to pay online, or its online
        payment went through (``confirmation.due_for_confirmation``), and it
        is not canceled. ``confirmed_at`` is claimed with one ``UPDATE ...
        WHERE confirmed_at IS NULL`` on those terms, so any path may call
        this whenever it sees the order: its creation, and every
        observation of a settled payment (a webhook, applied or a repeat,
        the buyer's return, a poll, the sweep's read-back, a retry). The
        first to find it due confirms it; every other answers ``False``
        and announces nothing.

        The claim and the announcement commit together: when sending
        ``order_confirmed`` fails, the claim is rolled back with it, and the
        next observation of the payment confirms the order.
        """

        now = timezone.now()
        with transaction.atomic():
            claimed = (
                Order.objects.filter(
                    due_for_confirmation(),
                    pk=order.pk,
                    confirmed_at__isnull=True,
                )
                .exclude(status=OrderStatus.CANCELED)
                .update(confirmed_at=now)
            )
            if not claimed:
                return False
            order.confirmed_at = now
            # The receivers read the order as the claim found it: the
            # caller's copy may predate the payment that made it due.
            order_confirmed.send(
                sender=Order,
                order=Order.objects.select_related("pay_way").get(pk=order.pk),
            )
        logger.info("Order %s confirmed", order.id)
        return True

    @classmethod
    def suppress_customer_status_notifications(
        cls, order: Order, new_status: str
    ) -> None:
        """Pre-stamp metadata so the next ``new_status`` transition
        skips the customer email + WS toast.

        Used by chained transitions (DELIVERED → COMPLETED auto-advance,
        admin tracking promotion that hops PENDING → PROCESSING → SHIPPED,
        online payment succeeded firing PENDING → PROCESSING right
        before the order_received confirmation email lands) where the
        chained-into status would arrive at the customer's inbox /
        notification bell within ~ms of the previous one and feel like
        spam.

        Internal state still flows: ``order_status_changed`` signal
        fires, OrderHistory logs the transition, the post-save handler
        runs. Only the user-visible ``send_order_status_update_email``
        + ``notify_order_status_changed_live`` dispatches are skipped.

        ``status_update_reservation_key`` is the same key the email
        task uses to dedupe — pre-stamping it makes the task short-
        circuit. The matching ``suppress_status_ws_<status>`` flag
        is read by ``handle_order_status_changed`` for the live-
        notification dispatch.
        """
        email_flag = status_update_reservation_key(order.id, new_status)
        ws_flag = f"suppress_status_ws_{new_status}"
        if not order.metadata:
            order.metadata = {}
        order.metadata[email_flag] = True
        order.metadata[ws_flag] = True
        order.save(update_fields=["metadata"])

    @classmethod
    @transaction.atomic
    def maybe_advance_to_completed(
        cls, order: Order, *, silent_for_customer: bool = False
    ) -> Order:
        """Auto-advance ``order`` from DELIVERED to COMPLETED when paid
        (``order.lifecycle.confirmation.payment_went_through``): also one part
        of whose payment went back, before the rest was paid or since. The
        goods are with the customer and nothing is left to pay, so nothing
        else would ever move it.

        The canonical state-machine table allows DELIVERED → COMPLETED,
        but nothing in the wild was actually invoking it: online orders
        ended at DELIVERED, COD orders ended at DELIVERED + payment_
        status=PENDING (until the reconcile pass flips them). Without
        this helper, "completed" was an admin-only manual flip.

        Triggers from two call-sites:
        * Carrier event handlers (ACS poll, BoxNow webhook) right after
          they advance to DELIVERED for an already-paid online order.
          Pass ``silent_for_customer=True`` here — the customer just
          got the DELIVERED email + toast and a COMPLETED message ~ms
          later would feel like a duplicate.
        * COD reconcile, after booking the cash.
          Also passes ``silent_for_customer=True`` — the customer paid
          the courier in person and already received the DELIVERED
          notification; the reconcile is internal bookkeeping
          (site-owner decision 2026-07-11: it never emails customers).

        Idempotent and silent when the order is not eligible — a
        non-paid order or one already past DELIVERED no-ops.

        The columns it decides by are read under the row's lock, not taken
        from the caller's order, which may be older.
        """
        try:
            order.refresh_from_db(
                fields=["status", "payment_status", "payment_method"],
                from_queryset=Order.objects.select_for_update(),
            )
        except Order.DoesNotExist:
            return order
        if order.status != OrderStatus.DELIVERED:
            return order
        if not payment_went_through(order):
            return order
        # The suppression writes the whole of it back: from the row as it is,
        # not as the caller read it, or a mark written since is undone (an
        # email's "sent", ``order.communications.email_claim``).
        order.refresh_from_db(fields=["metadata"])
        if silent_for_customer:
            cls.suppress_customer_status_notifications(
                order, OrderStatus.COMPLETED.value
            )
        try:
            return cls.update_order_status(order, OrderStatus.COMPLETED)
        except InvalidStatusTransitionError as exc:
            logger.warning(
                "Order %s DELIVERED -> COMPLETED auto-advance rejected by "
                "state machine: %s",
                order.id,
                exc,
            )
            return order

    @classmethod
    def get_user_orders(cls, user_id: int) -> QuerySet:
        """Get all orders for a user with optimized queryset."""
        return (
            Order.objects.for_list()
            .filter(user_id=user_id)
            .order_by("-created_at")
        )
