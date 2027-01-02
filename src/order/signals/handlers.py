import logging
from typing import Any

from django.db import connection, transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django_tenants.utils import schema_context
from djmoney.money import Money

from agent.outbox import record_order_changed
from order.accounting.credit_documents import request_credit_documents
from order.accounting.movement import (
    flag_a_movement_the_receipt_does_not_cover,
    parcel_left_unregistered,
)
from order.accounting.mydata.config import load_config as load_mydata_config
from order.accounting.receipt_rules import (
    PRE_SHIPMENT_STATUSES,
    receipt_issuable,
)
from order.accounting.return_documents import (
    carrier_returned_parcel,
    order_marked_returned,
)
from order.communications.email_claim import OrderMark
from order.communications.notifications import (
    notify_order_created_live,
    notify_order_refunded_live,
    notify_order_status_changed_live,
    notify_payment_confirmed_live,
)
from order.enum.status import (
    OrderStatus,
    PaymentStatus,
)
from order.lifecycle.confirmation import paid_online, payment_went_through
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.invoice import Invoice, MyDataStatus
from order.models.item import OrderItem
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.payments.payment_review import amount_to_task_argument
from order.signals import (
    order_canceled,
    order_completed,
    order_confirmed,
    order_created,
    order_delivered,
    order_paid,
    order_parcel_returned,
    order_refunded,
    order_sale_restored,
    order_shipment_cancel_answered,
    order_shipment_dispatched,
    order_shipped,
    order_status_changed,
    order_stored_value_returned,
    payment_after_cancel_recorded,
    payment_mismatch_flagged,
    refund_attempt_declined,
    refund_attempt_settled,
)
from order.tasks.credit_receipts import settle_canceled_receipt
from order.tasks.email import (
    alert_payment_after_cancel_task,
    alert_payment_mismatch_task,
    send_admin_new_order_email,
    send_order_confirmation_email,
    send_order_status_update_email,
    send_refund_confirmation_email,
)
from order.tasks.mydata import send_invoice_to_mydata
from order.tasks.receipts import (
    INVOICE_EMAIL_SENT_FLAG,
    generate_order_invoice,
    issue_receipt_for_pickup,
    send_invoice_email,
)
from order.tasks.shipping_email import (
    send_shipping_notification_email,
)
from order.withdrawals.service import WithdrawalService
from shipping.tasks import catch_up_order_with_its_parcel
from shipping.voucher_requests import end_parcel_here
from tenant.celery import dispatch_on_commit

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Order, dispatch_uid="order.handle_order_post_save")
def handle_order_post_save(
    sender: type[Order], instance: Order, created: bool, **kwargs: Any
) -> None:
    """Handle order post-save signal."""
    # Capture the active schema BEFORE registering on_commit callbacks.
    # A save inside a webhook's schema_context commits AFTER that
    # context exits, so the deferred signal emission (and every
    # receiver + task dispatch it triggers) would otherwise run against
    # the public schema. Re-entering schema_context here keeps the
    # whole downstream chain — ORM reads and TenantTask header
    # stamping — in the owning tenant's schema.
    _schema = connection.schema_name

    if created:

        def send_created_signal():
            with schema_context(_schema):
                order_created.send(sender=sender, order=instance)
                logger.debug(
                    "Sent order_created signal for new order %s", instance.id
                )

        # Defer to on_commit so the Celery task sees the committed row.
        transaction.on_commit(send_created_signal)
        return

    # A change this save did not write is told by the one that writes it.
    written = Order.tracked_in(kwargs.get("update_fields"))
    status_changed = (
        "status" in written
        and hasattr(instance, "_original_status")
        and instance._original_status != instance.status
    )
    if status_changed:
        # Defer to on_commit so the Celery task dispatched by the
        # signal handler sees the committed row (same pattern as
        # the `created` branch above).
        _old = instance._original_status
        _new = instance.status

        def send_status_changed_signal(
            _sender=sender,
            _instance=instance,
            _old=_old,
            _new=_new,
        ):
            with schema_context(_schema):
                order_status_changed.send(
                    sender=_sender,
                    order=_instance,
                    old_status=_old,
                    new_status=_new,
                )
                logger.debug(
                    "Sent order_status_changed signal for order %s (%s -> %s)",
                    _instance.id,
                    _old,
                    _new,
                )

        transaction.on_commit(send_status_changed_signal)

    tracking_changed = (
        not written.isdisjoint({"tracking_number", "shipping_carrier"})
        and hasattr(instance, "_original_tracking_number")
        and hasattr(instance, "_original_shipping_carrier")
        and (
            instance._original_tracking_number,
            instance._original_shipping_carrier,
        )
        != (instance.tracking_number, instance.shipping_carrier)
    )
    if tracking_changed:
        # In the save's own transaction: whoever writes the number holds the
        # order locked, as whoever asks for its voucher does.
        end_parcel_here(instance)
        dispatch_on_commit(catch_up_order_with_its_parcel, [instance.pk])

    # Fires, both fields set, whenever the order's tracking becomes a value
    # it did not have (set for the first time, or replaced: another number
    # staff wrote, a voucher made after one was canceled), and whenever
    # ``Order.add_tracking_info`` records it, unchanged values included (the
    # voucher number staff typed, which the carrier then records). Any other
    # save with the same values fires
    # nothing. Every receiver is safe to run again: the tracking email is
    # sent once (``shipping_notification_email_sent``), and the receipt is
    # issued once (``issue_receipt_when_the_shipment_is_live``: an order's
    # receipt is never issued twice). Fire on commit to avoid a race where
    # the Celery task reads a not-yet-visible row.
    tracking_dispatched = (
        bool(instance.tracking_number)
        and bool(instance.shipping_carrier)
        and (getattr(instance, "_tracking_recorded", False) or tracking_changed)
    )
    if tracking_dispatched:

        def send_shipment_dispatched() -> None:
            with schema_context(_schema):
                order_shipment_dispatched.send(
                    sender=sender,
                    order=instance,
                    tracking_number=instance.tracking_number,
                    shipping_carrier=instance.shipping_carrier,
                )
                logger.debug(
                    "Sent order_shipment_dispatched signal for order %s",
                    instance.id,
                )

        transaction.on_commit(send_shipment_dispatched)

    # The agent gateway's order event: one per save that changed the
    # order status, the payment status (which can move without a status
    # change, e.g. a refund) or set tracking info, for an order an agent
    # placed (``agent.outbox``). The gateway renders the order as it is
    # when the event is sent, so one event covers a save that changed
    # several of them at once.
    payment_status_changed = (
        "payment_status" in written
        and hasattr(instance, "_original_payment_status")
        and instance._original_payment_status != instance.payment_status
    )
    # An order whose payment closed without a sale (a collect-on-delivery
    # parcel that came back, ``Order.settle_unpaid_payment``) owes its
    # receipt a credit document if the receipt was already issued.
    if (
        payment_status_changed
        and instance.payment_status == PaymentStatus.CANCELED
    ):
        request_credit_documents(instance.id)

    if status_changed or payment_status_changed or tracking_dispatched:
        record_order_changed(instance.id)


@receiver(order_created, dispatch_uid="order.handle_order_created")
def handle_order_created(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """Handle order creation.

    An order with nothing left to pay online (cash or card on delivery,
    BOX NOW pay on the go, bank transfer, an online payment already taken)
    is confirmed now, which announces it (:func:`handle_order_confirmed`).
    A card order is confirmed only when its payment settles: until then
    neither the customer nor the store is told anything.
    """
    OrderHistory.log_note(order=order, note="Order created")
    OrderLifecycleService.confirm(order)


@receiver(order_confirmed, dispatch_uid="order.handle_order_confirmed")
def handle_order_confirmed(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """Announce an order ``OrderLifecycleService.confirm`` just confirmed:
    the customer's confirmation email, the staff "New order" email and one
    in-app note, the payment going through for an order paid online and
    the order being placed otherwise. The task drops a guest's note."""
    dispatch_on_commit(send_order_confirmation_email, [order.id])
    dispatch_on_commit(send_admin_new_order_email, [order.id])
    if order.user_id:
        dispatch_on_commit(
            notify_payment_confirmed_live
            if paid_online(order)
            else notify_order_created_live,
            [order.id],
        )


@receiver(
    order_status_changed, dispatch_uid="order.handle_order_status_changed"
)
def handle_order_status_changed(
    sender: type[Order],
    order: Order,
    old_status: str,
    new_status: str | None = None,
    **kwargs: Any,
) -> None:
    """Handle order status change."""
    if new_status is None:
        new_status = order.status

    OrderHistory.log_status_change(
        order=order, previous_status=old_status, new_status=new_status
    )

    # Customer-notifications suppression flag (set by
    # OrderLifecycleService.suppress_customer_status_notifications for chained
    # transitions where the customer just got the previous status's
    # email/toast and a second one ms later would feel like spam, e.g.
    # the DELIVERED → COMPLETED auto-advance). Gates both the email and
    # the WS toast below so they stay in lockstep.
    suppress_customer = bool(
        order.metadata
        and order.metadata.get(f"suppress_status_ws_{new_status}")
    )

    if not suppress_customer:
        if new_status == OrderStatus.SHIPPED.value:
            dispatch_on_commit(send_shipping_notification_email, [order.id])
        elif new_status not in (
            OrderStatus.PENDING.value,
            OrderStatus.PROCESSING.value,
        ):
            dispatch_on_commit(
                send_order_status_update_email, [order.id, new_status]
            )

    # Live in-app notification. ``notify_order_status_changed_live``
    # filters internally for statuses we actually want to surface in the
    # bell (PROCESSING, SHIPPED, DELIVERED, COMPLETED, CANCELED), so
    # dispatching unconditionally is safe and centralises the policy in
    # one place (``order.communications.notifications._ORDER_STATUS_COPY``).
    if order.user_id and not suppress_customer:
        dispatch_on_commit(
            notify_order_status_changed_live, [order.id, new_status]
        )

    if new_status == OrderStatus.SHIPPED.value:
        order_shipped.send(sender=sender, order=order)

    elif new_status == OrderStatus.DELIVERED.value:
        order_delivered.send(sender=sender, order=order)

    elif new_status == OrderStatus.CANCELED.value:
        order_canceled.send(
            sender=sender, order=order, previous_status=old_status
        )

    elif new_status == OrderStatus.COMPLETED.value:
        order_completed.send(sender=sender, order=order)

    elif (
        new_status == OrderStatus.PROCESSING.value
        and payment_went_through(order)
        and not hasattr(order, "_paid_signal_sent")
    ):
        order_paid.send(sender=sender, order=order)
        object.__setattr__(order, "_paid_signal_sent", True)
        logger.debug("Sent order_paid signal for order %s", order.id)

    logger.info(
        "Order %s status changed from %s to %s",
        order.id,
        old_status,
        new_status,
    )


@receiver(
    order_shipment_dispatched,
    dispatch_uid="order.email_shipment_dispatched",
)
def email_shipment_dispatched(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """Dispatch the customer's carrier-tracking email when tracking lands.

    Fires when the order transitions from "no tracking" to "has
    tracking + carrier" — i.e. a courier voucher minted. On a normal
    COD/online order that happens at voucher-mint while the order is
    still PROCESSING, so the shipping-notification task self-defers
    (it only sends once ``status == SHIPPED``). This receiver exists
    for the inverse ordering: an admin who flips the order to SHIPPED
    first and attaches the tracking number afterwards — here the
    SHIPPED transition deferred, and this fire is the one that
    actually sends.

    The task is idempotent on the ``shipping_notification_email_sent``
    metadata flag, so the two dispatch points (this signal and the
    SHIPPED status transition) collapse to a single email. Deferred to
    ``transaction.on_commit`` so the worker sees the persisted
    tracking_number.
    """
    dispatch_on_commit(send_shipping_notification_email, [order.id])


@receiver(
    pre_save, sender=OrderItem, dispatch_uid="order.handle_order_item_pre_save"
)
def handle_order_item_pre_save(
    sender: Any, instance: Any, **kwargs: Any
) -> None:
    """Remember whether the line was restocked before this save.

    Nothing else about a placed line changes after checkout (its product,
    quantity and price are a record, and no admin or API route edits them),
    so the restock flag is all the post-save handler compares.
    """
    if not instance.pk:
        return
    try:
        instance._original_is_refunded = sender.objects.values_list(
            "is_refunded", flat=True
        ).get(pk=instance.pk)
    except sender.DoesNotExist:
        return
    except Exception:
        logger.exception("Error in handle_order_item_pre_save")


@receiver(
    post_save,
    sender=OrderItem,
    dispatch_uid="order.handle_order_item_post_save",
)
def handle_order_item_post_save(
    sender: type[OrderItem], instance: OrderItem, created: bool, **kwargs: Any
) -> None:
    """Log a line added to an order, and a line marked restocked."""
    if created:
        # Stock is managed by StockManager (either via convert_reservation_to_sale
        # or decrement_stock in CheckoutService.create_order_from_cart).
        # We do NOT decrement stock here to avoid double-decrementing.
        # This signal handler only logs the order history.

        try:
            order = instance.order

            OrderHistory.log_note(
                order=order,
                note=f"Item {instance.product_name or 'Unknown'} added to order",
            )
            logger.debug(
                "Order item %s created for order %s", instance.id, order.id
            )
        except Exception:
            logger.exception("Error handling order item creation")

    if (
        hasattr(instance, "_original_is_refunded")
        and instance.is_refunded != instance._original_is_refunded
    ):
        try:
            OrderHistory.log_note(
                order=instance.order,
                note=(
                    f"Item {instance.product_name or 'Unknown'} "
                    f"marked as {'refunded' if instance.is_refunded else 'not refunded'}"
                ),
            )
        except Exception:
            logger.exception(
                "Error logging order history for refund change",
            )


@receiver(order_shipped, dispatch_uid="order.handle_order_shipped")
def handle_order_shipped(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """Handle order shipped signal.

    The defensive ``update_order_status`` below exists only for callers
    that emit ``order_shipped`` directly (tests, admin tooling) without
    routing through the state machine. It must only *advance* a
    not-yet-shipped order — never regress one already past SHIPPED.

    When a carrier poll (ACS/BoxNow) sees a same-poll PROCESSING →
    DELIVERED jump it bridges by writing SHIPPED then DELIVERED on the
    same ``order`` instance inside one transaction. By the time the
    SHIPPED transition's ``on_commit`` hook re-emits ``order_shipped``,
    ``order.status`` already reads DELIVERED, so a blind
    ``update_order_status(order, SHIPPED)`` raised
    ``InvalidStatusTransitionError`` (DELIVERED → SHIPPED). That
    exception aborted the remaining commit hooks and silently dropped the
    customer's DELIVERED email + notification (prod orders, 2026-07-17).
    """
    pre_shipped = (OrderStatus.PENDING.value, OrderStatus.PROCESSING.value)
    if order.status in pre_shipped:
        logger.info("Updating order %s status to shipped", order.id)
        OrderLifecycleService.update_order_status(order, OrderStatus.SHIPPED)
    else:
        # Already at/past SHIPPED (e.g. a carrier same-poll
        # PROCESSING→DELIVERED bridge). Skipping the defensive re-bump is
        # intentional — logged so the "why didn't order_shipped advance
        # the status?" question is answerable without re-deriving it.
        logger.debug(
            "handle_order_shipped: order %s already at %s (past SHIPPED) "
            "— skipping defensive status bump",
            order.id,
            order.status,
        )

    OrderHistory.log_shipping_update(
        order=order,
        previous_value={"status": OrderStatus.PENDING.value},
        new_value={"status": OrderStatus.SHIPPED.value},
    )
    # Email is sent by handle_order_status_changed via
    # send_order_status_update_email (uses the shipped template)

    # A receipt with movement that AADE has not answered for goes on as a
    # document whose movement started during a loss of connection: stamped
    # before anything sends it again, and sent at once. Otherwise the
    # retail receipt is issued when the shipment starts (ΕΛΠ art. 13(a)).
    # Idempotent: ``generate_order_invoice`` issues it once, so an order a
    # carrier took, whose receipt was issued when its voucher or parcel was
    # created (``issue_receipt_for_pickup``), gets nothing more.
    if parcel_left_unregistered(order.id):
        dispatch_on_commit(send_invoice_to_mydata, [order.id])
    elif (
        receipt_issuable(order) and load_mydata_config().issues_automatically()
    ):
        dispatch_on_commit(generate_order_invoice, [order.id])
    flag_a_movement_the_receipt_does_not_cover(order)
    # A receipt with movement indication registered before the pickup
    # reaches the customer now that the parcel left
    # (``Invoice.awaits_the_parcel``). SHIPPED is committed, so this reads
    # after it; ``send_invoice_to_mydata`` reads the order after it stores
    # the MARK, so whichever comes second sends it. The email task sends
    # it once, and only while it ``is_deliverable`` (one staff canceled as
    # issued in error is not).
    if (
        Invoice.objects.in_force()
        .filter(
            order_id=order.id,
            mydata_mark__isnull=False,
            mydata_status=MyDataStatus.CONFIRMED,
        )
        .exclude(movement={})
        .exists()
    ):
        dispatch_on_commit(send_invoice_email, [order.id])


@receiver(
    order_shipment_dispatched,
    dispatch_uid="order.issue_receipt_when_the_shipment_is_live",
)
def issue_receipt_when_the_shipment_is_live(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """A carrier's voucher or parcel was recorded on the order: its
    receipt, with movement indication, is issued now, before the pickup.

    Every path that makes a shipment live records it through
    ``Order.add_tracking_info`` (an ACS voucher minted or adopted, a BOX NOW
    parcel created, taken over or settled), which sends this signal each
    time the tracking changes, a voucher recorded over a number staff typed
    included, so none of them can skip the receipt.
    """
    if order.status in PRE_SHIPMENT_STATUSES and receipt_issuable(order):
        issue_receipt_for_pickup(order.id)


@receiver(
    order_shipment_cancel_answered,
    dispatch_uid="order.settle_receipt_once_the_courier_answered",
)
def settle_receipt_once_the_courier_answered(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """The courier answered the shipment cancel of a canceled order: its
    receipt set aside for cancel is settled now (``settle_canceled_receipt``)."""
    if Invoice.objects.filter(
        order_id=order.id, cancel_requested_at__isnull=False
    ).exists():
        dispatch_on_commit(settle_canceled_receipt, [order.id])


@receiver(order_canceled, dispatch_uid="order.settle_receipt_of_canceled_order")
def settle_receipt_of_canceled_order(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """A carrier order canceled before its parcel left: the cancel set its
    receipt aside under the order's lock
    (``receipt_rules.hold_receipt_for_cancel``), and now that it committed the
    receipt is settled (``settle_canceled_receipt``; again by the
    ``retry_receipts_with_mydata`` sweep while the courier has not
    answered)."""
    if (
        Invoice.objects.filter(
            order_id=order.id, cancel_requested_at__isnull=False
        )
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .exists()
    ):
        dispatch_on_commit(settle_canceled_receipt, [order.id])


@receiver(order_sale_restored, dispatch_uid="order.document_a_sale_put_back")
def document_a_sale_put_back(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """The customer kept the goods of an order whose sale had been undone
    (``order.lifecycle.kept_goods``): the sale gets its receipt, and what went
    back meanwhile its credits, where the first receipt still stands."""
    if order.invoice is None:
        # The mark was the first receipt's: the new one is emailed as well.
        OrderMark(INVOICE_EMAIL_SENT_FLAG, pk=order.pk).start_over(order)
        if (
            receipt_issuable(order)
            and load_mydata_config().issues_automatically()
        ):
            dispatch_on_commit(generate_order_invoice, [order.pk])
        return
    request_credit_documents(order.pk)


@receiver(
    order_parcel_returned, dispatch_uid="order.issue_return_receipt_of_parcel"
)
def issue_return_receipt_of_parcel(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """The carrier brought the undelivered parcel back: its goods owe myDATA
    a return receipt (``order.accounting.return_documents``)."""
    carrier_returned_parcel(order)


@receiver(
    order_status_changed, dispatch_uid="order.issue_return_receipt_of_order"
)
def issue_return_receipt_of_order(
    sender: type[Order],
    order: Order,
    old_status: str,
    new_status: str | None = None,
    **kwargs: Any,
) -> None:
    """The order was marked as returned, by staff or by its carrier: its
    parcel owes myDATA a return receipt if it came back undelivered."""
    if (new_status or order.status) == OrderStatus.RETURNED:
        order_marked_returned(order)


@receiver(order_delivered, dispatch_uid="order.handle_order_delivered")
def handle_order_delivered(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """Handle order delivered signal."""
    OrderHistory.log_shipping_update(
        order=order,
        previous_value={"status": OrderStatus.SHIPPED.value},
        new_value={"status": OrderStatus.DELIVERED.value},
    )
    # Email is sent by handle_order_status_changed via
    # send_order_status_update_email (uses the delivered template)


@receiver(order_completed, dispatch_uid="order.handle_order_completed")
def handle_order_completed(
    sender: type[Order], order: Order, **kwargs: Any
) -> None:
    """Handle order completed signal."""
    try:
        OrderHistory.log_note(order=order, note="Order completed")

        logger.info("Order %s marked as completed", order.id)

    except Exception:
        logger.exception("Error handling order_completed signal")


@receiver(order_refunded, dispatch_uid="order.handle_order_refunded")
def handle_order_refunded(
    sender: type[Order],
    order: Order,
    amount: Money,
    refund: PaymentTransaction,
    **kwargs: Any,
) -> None:
    """Handle order refunded signal, sent once per REFUND ledger row
    (``refund``) the ledger took."""
    try:
        refund_reason = kwargs.get("reason", "")

        OrderHistory.log_refund(
            order=order,
            refund_data={
                "amount": str(amount),
                "reason": refund_reason or "Not specified",
            },
        )

        # Live notification so the shopper learns about the refund without
        # having to check email. ``notify_order_refunded_live`` silently
        # drops guest orders.
        if order.user_id:
            dispatch_on_commit(notify_order_refunded_live, [order.id])

        # Email confirmation, one per refund: the task is queued for this
        # refund's ledger row and claims it before sending, so a task
        # delivered twice sends once and one refund's email cannot stand in
        # for another's. A refund the ledger already holds never signals
        # again (the provider's webhook for a refund this app made adds no
        # row), so the in-app and webhook paths cannot double-email the
        # customer. Guest orders DO get the email — unlike the live
        # notification which is account-bound, the email uses
        # ``order.email`` as the recipient.
        dispatch_on_commit(send_refund_confirmation_email, [refund.pk])

        # The refund's retail credit document (ΕΛΠ art. 12(4)), linked to
        # the receipt's MARK. Every refund path signals here once per
        # ledger row, which is what makes it one document per refund.
        request_credit_documents(order.id)

        logger.info("Order %s refunded", order.id)

    except Exception:
        logger.exception("Error handling order_refunded signal")


@receiver(
    order_stored_value_returned,
    dispatch_uid="order.handle_order_stored_value_returned",
)
def handle_order_stored_value_returned(
    sender: type[Order],
    order: Order,
    amount: Money,
    gift_card: Money,
    points: int,
    **kwargs: Any,
) -> None:
    """Handle a refund share that went back onto gift cards and points: no
    provider moved money, so there is no ledger row and no refund email,
    only the order's history. The refund that returns the last of it
    completes a paid order (REFUNDED), and the retail credit document for what
    the receipt still holds follows, as for any completed refund. An order
    whose money was never collected keeps its payment status, and is credited
    for the rest when it closes unpaid (CANCELED)."""
    try:
        OrderHistory.log_note(
            order=order,
            note=(
                f"Returned {amount} of the order's value: {gift_card} back "
                f"onto gift cards, {points} loyalty points restored. "
                f"Reason: {kwargs.get('reason') or 'Not specified'}"
            ),
        )
        # The receipt (if one exists) is credited for this value like for a
        # provider refund; before it exists the receipt was netted instead.
        request_credit_documents(order.id)
    except Exception:
        logger.exception("Error handling order_stored_value_returned signal")


@receiver(
    payment_after_cancel_recorded,
    dispatch_uid="order.handle_payment_after_cancel_recorded",
)
def handle_payment_after_cancel_recorded(
    sender: Any,
    order_id: int,
    payment_id: str,
    payment_method: str,
    **kwargs: Any,
) -> None:
    """Queue the alert about a charge booked on a canceled order, after the
    settlement's transaction commits (a rollback queues nothing)."""
    dispatch_on_commit(
        alert_payment_after_cancel_task,
        kwargs={
            "order_id": order_id,
            "payment_id": payment_id,
            "payment_method": payment_method,
        },
    )


@receiver(
    payment_mismatch_flagged,
    dispatch_uid="order.handle_payment_mismatch_flagged",
)
def handle_payment_mismatch_flagged(
    sender: Any,
    order_id: int,
    payment_id: str,
    provider: str,
    observed: Money | str,
    expected: Money,
    **kwargs: Any,
) -> None:
    """Queue the alert about a charge that does not match its order, after
    the settlement's transaction commits (a rollback queues nothing)."""
    dispatch_on_commit(
        alert_payment_mismatch_task,
        kwargs={
            "order_id": order_id,
            "payment_id": payment_id,
            "provider": provider,
            "observed": amount_to_task_argument(observed),
            "expected": amount_to_task_argument(expected),
        },
    )


@receiver(
    [refund_attempt_settled, refund_attempt_declined],
    dispatch_uid="order.settle_withdrawal_statements",
)
def settle_withdrawal_statements(
    sender: type[RefundAttempt], attempt: RefundAttempt, **kwargs: Any
) -> None:
    """A refund of the order was answered: its withdrawal statements are
    compared with what the refunds paid for
    (``WithdrawalService.recheck_statements``), whichever path answered the
    refund and whether or not it was made for a statement (a line refunded in
    full pays for every statement on it). One declined can be the last answer
    a statement waits for: a refund still in flight counts for nothing, and
    the share it loses can be a cent of rounding the units can do without."""
    WithdrawalService.recheck_after_commit(attempt.order_id)
