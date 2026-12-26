"""Order and payment email tasks."""

import logging
from decimal import Decimal

from djmoney.money import Money

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
)
from emails.send import send_email, was_sent
from order import confirmation_documents
from order.communications import due
from order.communications.email_claim import (
    ConfirmationMark,
    EmailClaim,
    OrderMark,
    RefundMark,
)
from order.emails.context import (
    STATUS_EMAIL_KEYS,
    OrderDispute,
    confirmation_type,
    pays_online,
    suggestion_strip_of,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    OrderStatus,
)
from order.models import (
    Order,
    PaymentTransaction,
)
from order.models.order import (
    status_update_reservation_key,
)
from order.payments.payment_review import (
    PaymentReviewService,
    amount_from_task_argument,
)
from recommendation.order_email import record_impression

logger = logging.getLogger(__name__)


@celery_app.task(
    name="order.tasks.send_order_confirmation_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_order_confirmation_email(
    self, order_id: int, again: bool = False
) -> bool:
    """Send the order confirmation email once per order
    (``order.communications.email_claim``), and once more each time staff ask
    for it (*again*, ``order.communications.send_again``).

    Once it went out, ``confirmation_email_sent_at`` in the order's metadata
    says when. Nothing is written for one that did not go out.
    """
    claim = EmailClaim(
        self,
        ConfirmationMark(order_id),
        email_type="order.received",
        about=f"confirmation email of order #{order_id}",
        again=again,
        due=due.confirmation_due,
    )
    try:
        # What an order paid online is told, also when its payment went back
        # before this ran and the history says that nothing was sent.
        if pays_online(
            Order.objects.select_related("pay_way").get(pk=order_id)
        ):
            claim.email_type = "order.payment_confirmed"
        if not claim.take():
            return True

        order = (
            Order.objects.select_related("user", "country", "region", "pay_way")
            .prefetch_related("pay_way__translations")
            .get(id=order_id)
        )
        email_type = claim.email_type = confirmation_type(order)
        # The confirmation is the contract's durable record: the model
        # withdrawal form, the terms the order was placed under and the notice
        # of the legal guarantee travel with it
        # (``order.confirmation_documents``).
        deliveries = send_email(
            email_type,
            order,
            attachments=confirmation_documents.confirmation_attachments(order),
            again=again,
        )
        if not claim.settle(deliveries):
            return True
        subject = deliveries[0].subject

        suggestion_strip = suggestion_strip_of(order)
        if suggestion_strip is not None:
            record_impression(order, suggestion_strip)

        # The rendered subject goes into the log AND the order history:
        # it is the one thing the customer quotes back ("I got an email
        # saying delivered"), and it is what the translation overlay
        # can silently change underneath the template.
        logger.info(
            "Order confirmation email sent for order #%s (%s): %r",
            order.id,
            email_type,
            subject,
            extra={
                "order_id": order.id,
                "email": order.email,
                "email_type": email_type,
                "subject": subject,
            },
        )

        claim.note(
            order,
            f"Order confirmation email sent to {order.email} — "
            f"subject: {subject}",
        )

        return True

    except Order.DoesNotExist:
        logger.error(
            "Could not send confirmation email - Order #%s not found",
            order_id,
            extra={"order_id": order_id},
        )
        return False

    except Exception as e:
        logger.error(
            "Error sending order confirmation email for order #%s: %s",
            order_id,
            e,
            extra={"order_id": order_id, "error": str(e)},
        )
        return claim.failed(e)


@celery_app.task(
    name="order.tasks.send_dispute_notification_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_dispute_notification_email(
    self, order_id: int, dispute_id: str, provider_code: str, lost: bool = False
) -> bool:
    """Notify staff that a *provider_code* dispute has been opened for an
    order, or (``lost``) that it closed against the merchant and the money
    was recorded as a chargeback.

    Sends to the staff group email configured via ``INFO_EMAIL``.  Does NOT
    change order status — that is a manual decision.  Includes structured
    log fields so ops can correlate the Celery log line with the provider
    dashboard entry.
    """
    try:
        order = Order.objects.select_related("user", "pay_way").get(id=order_id)

        # Staff-facing: the pipeline renders in the store's own language.
        deliveries = send_email(
            "team.dispute_lost" if lost else "team.dispute_opened",
            OrderDispute(
                order=order, dispute_id=dispute_id, provider_code=provider_code
            ),
        )
        if not was_sent(deliveries):
            logger.warning(
                "send_dispute_notification_email: not sent (%s) — skipping",
                deliveries[0].status,
                extra={"order_id": order_id, "dispute_id": dispute_id},
            )
            return False

        logger.info(
            "Dispute notification email sent for order #%s (dispute=%s)",
            order_id,
            dispute_id,
            extra={"order_id": order_id, "dispute_id": dispute_id},
        )
        return True

    except Order.DoesNotExist:
        logger.error(
            "Could not send dispute notification — Order #%s not found",
            order_id,
            extra={"order_id": order_id, "dispute_id": dispute_id},
        )
        return False


@celery_app.task(
    name="order.tasks.send_admin_new_order_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_admin_new_order_email(self, order_id: int) -> bool:
    """Notify the store operator that a new order has been placed.

    This is a MERCHANT-facing alert, not a platform one: it goes to the
    store's operators (``emails.recipients.store_operators``: its contact
    and owner addresses) FROM the store's sender, so each store's operator
    gets their own orders (NOT ``settings.ADMINS``, which is the SaaS
    platform's admin list shared across all tenants). A store with neither
    address, or one that switched the alert off, sends nothing and the task
    returns ``False``.
    """
    try:
        order = (
            Order.objects.select_related("user", "country", "region", "pay_way")
            .prefetch_related("pay_way__translations")
            .get(id=order_id)
        )

        # Merchant-facing: the pipeline renders in the store's own language.
        deliveries = send_email("team.new_order", order)
        if not was_sent(deliveries):
            logger.warning(
                "send_admin_new_order_email: not sent (%s) — skipping",
                deliveries[0].status,
                extra={"order_id": order_id},
            )
            return False

        logger.info(
            "Merchant new-order email sent for order #%s",
            order_id,
            extra={"order_id": order_id},
        )
        return True

    except Order.DoesNotExist:
        logger.error(
            "Could not send merchant new-order email — Order #%s not found",
            order_id,
            extra={"order_id": order_id},
        )
        return False


@celery_app.task(
    name="order.tasks.send_refund_confirmation_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_refund_confirmation_email(
    self, refund_id: int, again: bool = False
) -> bool:
    """Tell the customer about ONE refund: a ``PaymentTransaction`` REFUND.

    Triggered from ``handle_order_refunded``, which queues one task per
    refund the ledger takes, so every refund path converges here — the
    in-app refund (``RefundService.refund_order``), the staff Refund
    action, and dashboard refunds arriving as ``charge.refunded`` / Viva
    reversal webhooks. An order refunded in parts therefore sends one
    email per part, each marked on its own row (``RefundMark``):
    a task delivered twice sends once, and one refund's task cannot
    swallow another's email. A refund the ledger already holds never
    signals again, so there is no second email for the webhook that
    reports a refund this app made. Staff can ask for one once more
    (*again*, ``order.communications.send_again``).

    Sends the ``order.refunded`` email type, which renders
    ``emails/order/order_refunded.html`` (it builds on
    ``emails/base/order_status.html``'s REFUNDED branch).
    """
    claim = EmailClaim(
        self,
        RefundMark(refund_id),
        email_type="order.refunded",
        about=f"email of refund #{refund_id}",
        again=again,
        due=lambda order: all(
            due.refund_stands(each)
            for each in order.payment_transactions.filter(pk=refund_id)
        ),
    )
    try:
        refund = PaymentTransaction.objects.select_related(
            "order__user", "order__country", "order__region", "order__pay_way"
        ).get(pk=refund_id, kind=PaymentTransactionKind.REFUND)
        order = refund.order
        claim.which = str(refund.amount)
        if not claim.take():
            return True
        if not claim.settle(send_email("order.refunded", refund, again=again)):
            return True

        claim.note(
            order,
            f"Refund confirmation email sent to {order.email} "
            f"({refund.amount})",
        )

        logger.info(
            "Refund confirmation email sent for refund #%s of order #%s",
            refund_id,
            order.id,
            extra={"order_id": order.id, "email": order.email},
        )
        return True

    except PaymentTransaction.DoesNotExist:
        logger.error(
            "Could not send refund confirmation email — refund #%s not found",
            refund_id,
            extra={"refund_id": refund_id},
        )
        return False

    except Exception as e:
        logger.error(
            "Error sending refund confirmation email for refund #%s: %s",
            refund_id,
            e,
            extra={"refund_id": refund_id, "error": str(e)},
        )
        return claim.failed(e)


@celery_app.task(
    name="order.tasks.send_order_status_update_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
    retry_backoff=True,
    retry_jitter=True,
)
def send_order_status_update_email(
    self, order_id: int, status: OrderStatus, again: bool = False
) -> bool:
    """Send a status-update email for an order, once per status it reaches
    (``order.communications.email_claim``), and once more each time staff ask
    for it (*again*, ``order.communications.send_again``)."""
    # Internal-only milestones never get their own customer email:
    #   • PENDING — covered by the order-received confirmation.
    #   • PROCESSING — an internal "we're preparing it" step,
    #     covered by order-received (offline) or the payment-
    #     confirmed notification (online). Surfacing it as its own
    #     email produced a duplicate right after the confirmation.
    #   • SHIPPED — owned by the dedicated
    #     ``send_shipping_notification_email`` task, which carries
    #     the tracking number and only fires once the parcel is
    #     genuinely in transit. Routing it through the generic
    #     status template here would double-send.
    if status in (
        OrderStatus.PENDING,
        OrderStatus.PENDING.value,
        OrderStatus.PROCESSING,
        OrderStatus.PROCESSING.value,
        OrderStatus.SHIPPED,
        OrderStatus.SHIPPED.value,
    ):
        return True

    email_type = STATUS_EMAIL_KEYS[status]
    claim = EmailClaim(
        self,
        OrderMark(status_update_reservation_key(order_id, status), pk=order_id),
        email_type=email_type,
        about=f"{status} email of order #{order_id}",
        again=again,
        due=lambda order: due.told_status(order) == status,
    )
    try:
        order = Order.objects.select_related(
            "user", "country", "region", "pay_way"
        ).get(id=order_id)

        if not claim.take():
            return True

        deliveries = send_email(email_type, order, again=again)
        if not claim.settle(deliveries):
            return True
        subject = deliveries[0].subject

        logger.info(
            "Order status update email sent for order #%s - Status: %s "
            "(%s): %r",
            order.id,
            status,
            email_type,
            subject,
            extra={
                "order_id": order.id,
                "status": status,
                "email": order.email,
                "email_type": email_type,
                "subject": subject,
            },
        )

        claim.note(
            order,
            f"Status update email sent to {order.email} for {status} "
            f"status — subject: {subject}",
        )

        return True

    except Order.DoesNotExist:
        logger.error(
            f"Could not send status update email - Order #{order_id} not found",
            extra={"order_id": order_id, "status": status},
        )
        return False

    except Exception as e:
        logger.error(
            f"Error sending order status update email for order #{order_id}: {e!s}",
            extra={"order_id": order_id, "status": status, "error": str(e)},
        )
        return claim.failed(e)


@celery_app.task(
    name="order.tasks.alert_payment_without_order_task",
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    bind=True,
)
def alert_payment_without_order_task(
    self, payment_id: str, amount: str, currency: str
) -> bool:
    """Alert staff to a succeeded Stripe payment of the store that no order
    carries (``PaymentReviewService.report_payment_without_order``). Returns whether
    an order carries it, so nothing was sent.

    Queued after the webhook committed, so a mail that fails is retried
    here: Stripe has had its answer and sends nothing again. Nothing is sent
    when an order carries the payment by the time the task runs.

    Each redelivery of Stripe's event queues a new task, so the alert holds a
    claim on the payment whose value is this task's id
    (``PaymentReviewService.alert_payment_without_order``): a copy of this
    task goes on, the mail pipeline sends its delivery once, and another
    task's claim stands it down.
    """

    if Order.objects.all_with_deleted().filter(payment_id=payment_id).exists():
        return True
    PaymentReviewService.alert_payment_without_order(
        payment_id,
        captured=Money(Decimal(amount), currency),
        task_id=self.request.id,
    )
    return False


@celery_app.task(
    name="order.tasks.alert_payment_after_cancel_task",
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def alert_payment_after_cancel_task(
    order_id: int, payment_id: str, payment_method: str
) -> None:
    """Alert staff to a charge booked on a CANCELED order
    (``PaymentReviewService.record_payment_after_cancel``).

    Queued after the settlement committed, so a mail that fails is retried
    here, and a settlement that rolled back queued nothing. Copies of the
    task (a retry, a message delivered again) send once through the mail
    pipeline's delivery record, keyed on the task id; the settlement's
    metadata marker stops a second dispatch.
    """
    PaymentReviewService.alert_payment_after_cancel(
        order_id, payment_id=payment_id, payment_method=payment_method
    )


@celery_app.task(
    name="order.tasks.alert_payment_mismatch_task",
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def alert_payment_mismatch_task(
    order_id: int,
    payment_id: str,
    provider: str,
    observed: str | dict[str, str],
    expected: dict[str, str],
) -> None:
    """Alert staff to a confirmed charge that does not match its order
    (``PaymentReviewService.flag_payment_mismatch``).

    ``observed`` and ``expected`` arrive as
    ``amount_to_task_argument`` made them. Queued after the settlement
    committed, so a mail that fails is retried here, and a settlement that
    rolled back queued nothing. Copies of the task send once through the
    mail pipeline's delivery record, keyed on the task id; the settlement's
    payment marker (``MISMATCH_ALERTED_PAYMENTS_KEY``) stops a second
    dispatch.
    """
    expected_amount = amount_from_task_argument(expected)
    if isinstance(expected_amount, str):
        raise TypeError("A payment mismatch's expected amount is money")
    PaymentReviewService.alert_payment_mismatch(
        order_id,
        payment_id=payment_id,
        provider=provider,
        observed=amount_from_task_argument(observed),
        expected=expected_amount,
    )
