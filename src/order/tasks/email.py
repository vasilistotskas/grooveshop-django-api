"""Order and payment email tasks."""

import logging
from decimal import Decimal

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from djmoney.money import Money

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    is_permanent_failure,
)
from emails.send import send_email, was_sent
from order import confirmation_documents
from order.emails.context import (
    STATUS_EMAIL_KEYS,
    OrderDispute,
    is_paid_online,
    suggestion_strip_of,
)
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    OrderStatus,
)
from order.lifecycle.confirmation import CONFIRMATION_EMAIL_SENT_AT_KEY
from order.models import (
    Order,
    OrderHistory,
    PaymentTransaction,
    RefundNotification,
)
from order.models.order import (
    status_update_reservation_key,
)
from order.payments.payment_review import (
    PaymentReviewService,
    amount_from_task_argument,
)
from recommendation.order_email import record_impression
from shipping.services import ShippingService

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────
# send_order_confirmation_email idempotency
#
# Design: two-layer guard to survive both concurrent fires AND
# worker OOM-kills mid-send.
#
# Layer 1 — permanent DB timestamp (``confirmation_email_sent_at``):
#   Written once after a successful send. Any retry that finds this
#   key set skips immediately without touching Redis.
#
# Layer 2 — Redis execution lock (``CONFIRMATION_EMAIL_LOCK_TTL`` TTL):
#   Acquired via cache.add() (atomic "set-if-not-exists") before the
#   send attempt. Prevents concurrent workers from both sending when
#   the DB flag has not yet been written (the window between "lock
#   acquired" and "DB write committed"). If the worker is OOM-killed
#   mid-send the lock auto-expires and the next retry can claim it.
#
# Contrast with the old pattern (boolean flag set at reserve time):
#   Old: flag set → worker killed → flag stays True → customer never
#         receives confirmation.
#   New: lock acquired → worker killed → lock expires in 60 s →
#         next retry claims lock → send succeeds → DB flag written.
# ──────────────────────────────────────────────────────────────
CONFIRMATION_EMAIL_LOCK_PREFIX = "order:confirm_email_lock:"
# TTL for the execution lock. Long enough for a slow SMTP send; short
# enough that a dead worker's lock expires quickly so a retry can proceed.
CONFIRMATION_EMAIL_LOCK_TTL = 90  # seconds


def _confirmation_lock_key(order_id: int) -> str:
    return f"{CONFIRMATION_EMAIL_LOCK_PREFIX}{order_id}"


def _confirmation_already_sent(metadata: dict | None) -> bool:
    """Return True if the permanent DB timestamp shows the email was sent."""
    return bool((metadata or {}).get(CONFIRMATION_EMAIL_SENT_AT_KEY))


def _mark_confirmation_sent(order_id: int) -> None:
    """Write the permanent sent-at timestamp and release the Redis lock."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if order is None:
            return
        if not order.metadata:
            order.metadata = {}
        order.metadata[CONFIRMATION_EMAIL_SENT_AT_KEY] = (
            timezone.now().isoformat()
        )
        order.save(update_fields=["metadata"])
    # Release the execution lock immediately after the DB commit so the
    # next accidental duplicate call sees the DB flag instead of waiting
    # for the TTL.
    cache.delete(_confirmation_lock_key(order_id))


@celery_app.task(
    name="order.tasks.send_order_confirmation_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_order_confirmation_email(self, order_id: int) -> bool:
    """Send the order confirmation email exactly once per order.

    Idempotency design (worker-kill safe):
    - Permanent guard: ``confirmation_email_sent_at`` DB timestamp. Once
      set, no further sends occur regardless of how many times the task
      is called.
    - Execution lock: Redis key with a short TTL. Prevents concurrent
      workers from both sending while the DB flag is not yet written.
      If the worker is OOM-killed mid-send the lock auto-expires so the
      next retry can proceed — this is the fix for the bug where the old
      boolean flag (set before the send) would permanently block resends
      after a worker kill.
    """
    try:
        # Fast path: check permanent DB flag before touching Redis.
        # Use .values() to avoid triggering Order.__init__'s lazy-loading
        # of deferred fields — .only() causes infinite recursion via the
        # _original_tracking_number descriptor on Order.__init__.
        meta_row = Order.objects.filter(id=order_id).values("metadata").first()
        if meta_row is None:
            logger.error(
                "Could not send confirmation email - Order #%s not found",
                order_id,
                extra={"order_id": order_id},
            )
            return False

        if _confirmation_already_sent(meta_row["metadata"]):
            logger.info(
                "Order confirmation email already sent for order #%s, skipping",
                order_id,
            )
            return True

        # Try to acquire the execution lock. cache.add() is atomic:
        # returns True only if the key did not already exist.
        lock_key = _confirmation_lock_key(order_id)
        lock_acquired = cache.add(lock_key, "1", CONFIRMATION_EMAIL_LOCK_TTL)
        if not lock_acquired:
            # Another worker is currently in the send window. Log and
            # bail — either that worker will succeed and set the permanent
            # flag, or it will die and the lock will expire.
            logger.info(
                "Order #%s confirmation email send already in progress "
                "(execution lock held), skipping",
                order_id,
            )
            return True

        # We hold the lock. Fetch the full order for rendering.
        order = (
            Order.objects.select_related("user", "country", "region", "pay_way")
            .prefetch_related("pay_way__translations")
            .get(id=order_id)
        )

        # Double-check permanent flag under DB read — another worker may
        # have committed the sent_at timestamp while we were fetching.
        if _confirmation_already_sent(order.metadata):
            cache.delete(lock_key)
            logger.info(
                "Order confirmation email already sent for order #%s "
                "(post-lock check), skipping",
                order_id,
            )
            return True

        email_type = (
            "order.payment_confirmed"
            if is_paid_online(order)
            else "order.received"
        )
        # The confirmation is the contract's durable record: the model
        # withdrawal form, the terms the order was placed under and the notice
        # of the legal guarantee travel with it
        # (``order.confirmation_documents``).
        deliveries = send_email(
            email_type,
            order,
            attachments=confirmation_documents.confirmation_attachments(order),
        )
        if not was_sent(deliveries):
            # The store's switch or a gate turned the mail off: nothing
            # went out, so no flag is written (a later call may send) and
            # the lock is given back.
            cache.delete(lock_key)
            logger.info(
                "Order #%s confirmation email (%s) not sent: %s",
                order_id,
                email_type,
                deliveries[0].status,
                extra={"order_id": order_id, "email_type": email_type},
            )
            return True
        [delivery] = deliveries
        subject = delivery.subject

        # Write permanent flag + release lock atomically (DB commit, then
        # cache.delete). From this point on every future call to this task
        # will short-circuit on the DB flag.
        _mark_confirmation_sent(order_id)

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

        OrderHistory.log_note(
            order=order,
            note=f"Order confirmation email sent to {order.email} — "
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

        retry_count = self.request.retries
        max_retries = self.max_retries

        if retry_count < max_retries:
            logger.info(
                "Retrying send_order_confirmation_email for order #%s "
                "(attempt %s/%s)",
                order_id,
                retry_count + 1,
                max_retries + 1,
            )
            raise self.retry(exc=e) from e

        # Permanent failure: release the lock so an admin can trigger a
        # manual resend. The DB flag is NOT set — the email was never sent.
        cache.delete(_confirmation_lock_key(order_id))
        return False


def _reserve_status_update_email(order_id: int, new_status: str) -> bool:
    """Atomically claim the status-update-email slot for (order, status).

    Returns True if this caller won the race and should proceed with the
    send, False if another caller has already sent (or is sending) the
    email. The reservation includes BOTH order_id AND new_status so
    different status transitions remain independent.
    Raises Order.DoesNotExist if the order is missing.
    """
    flag_key = status_update_reservation_key(order_id, new_status)
    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order_id)
        if order.metadata and order.metadata.get(flag_key):
            return False
        if not order.metadata:
            order.metadata = {}
        order.metadata[flag_key] = True
        order.save(update_fields=["metadata"])
    return True


def _release_status_update_email(order_id: int, new_status: str) -> None:
    """Clear the status-update-email reservation on permanent failure."""
    flag_key = status_update_reservation_key(order_id, new_status)
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if order is None or not order.metadata:
            return
        if order.metadata.pop(flag_key, None) is not None:
            order.save(update_fields=["metadata"])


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


def _claim_refund_email(refund: PaymentTransaction) -> bool:
    """Claim the confirmation email of *refund*, once.

    Reserve-before-send: the claim is the
    insert of a ``RefundNotification`` row, whose one-to-one on the refund
    makes the database decide between two tasks handed the same refund (a
    delivery repeated by the broker, a retry racing its original). Only the
    caller whose insert won gets ``True`` and sends; the other finds the
    row and stands down.
    """
    _notification, claimed = RefundNotification.objects.get_or_create(
        refund=refund
    )
    return claimed


def _release_refund_email(refund_id: int) -> None:
    """Give the claim back once the send has permanently failed, so the
    record does not say the customer was told when they were not."""
    RefundNotification.objects.filter(refund_id=refund_id).delete()


@celery_app.task(
    name="order.tasks.send_refund_confirmation_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_refund_confirmation_email(self, refund_id: int) -> bool:
    """Tell the customer about ONE refund: a ``PaymentTransaction`` REFUND.

    Triggered from ``handle_order_refunded``, which queues one task per
    refund the ledger takes, so every refund path converges here — the
    in-app refund (``RefundService.refund_order``), the staff Refund
    action, and dashboard refunds arriving as ``charge.refunded`` / Viva
    reversal webhooks. An order refunded in parts therefore sends one
    email per part, each claimed on its own row (``_claim_refund_email``):
    a task delivered twice sends once, and one refund's task cannot
    swallow another's email. A refund the ledger already holds never
    signals again, so there is no second email for the webhook that
    reports a refund this app made.

    The claim is made before the send, so a worker that dies between the
    two leaves the refund claimed and unsent: the price of never sending
    it twice. A send that fails for good releases the claim.

    Sends the ``order.refunded`` email type, which renders
    ``emails/order/order_refunded.html`` (it builds on
    ``emails/base/order_status.html``'s REFUNDED branch).
    """
    email_sent = False
    try:
        refund = PaymentTransaction.objects.select_related(
            "order__user", "order__country", "order__region", "order__pay_way"
        ).get(pk=refund_id, kind=PaymentTransactionKind.REFUND)
        order = refund.order
        # Every attempt claims, but only the first stands down when the
        # claim is not won: a retry may be holding the very claim an earlier
        # attempt of this run made.
        claimed = _claim_refund_email(refund)
        if not claimed and self.request.retries == 0:
            logger.info(
                "Refund confirmation email already claimed for refund #%s "
                "of order #%s, skipping",
                refund_id,
                order.id,
            )
            return True

        if not was_sent(send_email("order.refunded", refund)):
            logger.info(
                "Refund confirmation email for refund #%s not sent: turned off",
                refund_id,
            )
            return True
        email_sent = True

        OrderHistory.log_note(
            order=order,
            note=(
                f"Refund confirmation email sent to {order.email} "
                f"({refund.amount})"
            ),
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
        if email_sent:
            # The message is already with the relay. Whatever failed
            # after it (the history note, the logging call) must not put
            # the customer through a second refund confirmation email: a
            # retry here would send again, up to max_retries times.
            logger.error(
                "refund confirmation email for refund #%s was sent but the "
                "bookkeeping after it failed: %s",
                refund_id,
                e,
                extra={"refund_id": refund_id, "error": str(e)},
            )
            return True

        if self.request.retries < self.max_retries:
            raise self.retry(exc=e) from e
        # Out of attempts: give the claim back, so the refund is not
        # recorded as told when it was not, and a later dispatch can send.
        _release_refund_email(refund_id)
        return False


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
    self, order_id: int, status: OrderStatus
) -> bool:
    """Send a status-update email for an order.

    Idempotent via a per-(order, status) metadata reservation so concurrent
    retries and signal re-fires cannot double-send for the same transition.
    On permanent failure the reservation is released so an admin can
    trigger a manual resend.
    """
    email_sent = False
    try:
        # Only reserve on the first attempt to prevent the flag from
        # blocking legitimate retries after a transient failure.
        if (self.request.retries == 0) and (
            not _reserve_status_update_email(order_id, status)
        ):
            logger.info(
                "Status update email already sent (or reserved) "
                "for order #%s status=%s, skipping",
                order_id,
                status,
            )
            return True

        order = Order.objects.select_related(
            "user", "country", "region", "pay_way"
        ).get(id=order_id)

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
        deliveries = send_email(email_type, order)
        if not was_sent(deliveries):
            # The store switched this status mail off (delivered and
            # completed can be): the reservation stays, so a re-fired
            # signal does not ask again.
            logger.info(
                "Status update email for order #%s status=%s not sent: %s",
                order_id,
                status,
                deliveries[0].status,
            )
            return True
        email_sent = True
        [delivery] = deliveries
        subject = delivery.subject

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

        OrderHistory.log_note(
            order=order,
            note=f"Status update email sent to {order.email} for {status} "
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

        if email_sent:
            # The message is already with the relay. Whatever failed
            # after it (the history note, the logging call) must not put
            # the customer through a second order status update email — the
            # reservation is only consulted on the first attempt, so a
            # retry here would send again, up to max_retries times.
            logger.error(
                "order status update email for order #%s was sent but the bookkeeping "
                "after it failed: %s",
                order_id,
                e,
                extra={"order_id": order_id, "error": str(e)},
            )
            return True

        if self.request.retries < self.max_retries:
            logger.info(
                f"Retrying send_order_status_update_email for order #{order_id} "
                f"(attempt {self.request.retries + 1}/{self.max_retries + 1})"
            )
            raise self.retry(exc=e) from e

        # Unconditionally, NOT "if this attempt reserved": the slot is
        # claimed on attempt 0, which always retries while attempts
        # remain, so by the time control reaches here the claim was made
        # by an earlier attempt of this same run and a per-attempt flag
        # is always False. Guarding on one made the release dead code and
        # left the flag standing for a send that never happened.
        _release_status_update_email(order_id, status)

        return False


SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG = "shipping_notification_email_sent"


def has_tracking_to_send(order: Order) -> bool:
    """Whether *order* holds what the shipping email shows: a courier and a
    tracking number that is not of a canceled voucher. A cancel leaves its
    number on the order, and no parcel travels under it."""
    return bool(
        order.tracking_number and order.shipping_carrier
    ) and not ShippingService.is_canceled_number(
        order, order.tracking_number, order.shipping_carrier
    )


def shipped_email_waits(order: Order) -> bool:
    """Whether *order* left the store and its customer has not been told:
    :func:`send_shipping_notification_email` waits for its tracking
    (:func:`has_tracking_to_send`)."""
    return (
        order.status == OrderStatus.SHIPPED
        and SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG not in (order.metadata or {})
        and not has_tracking_to_send(order)
    )


def _reserve_shipping_notification_email(order_id: int) -> bool:
    """Atomically claim the shipping-notification-email slot for an order.

    Reserve-before-send, so concurrent fires of the
    ``order_shipment_dispatched`` signal (e.g. an admin manually
    re-saving tracking + a carrier event arriving in the same window)
    can't email the customer twice. Raises ``Order.DoesNotExist`` if
    the order is missing so the caller's logging path stays
    consistent with the rest of the file.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order_id)
        if order.metadata and order.metadata.get(
            SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG
        ):
            return False
        if not order.metadata:
            order.metadata = {}
        order.metadata[SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG] = True
        order.save(update_fields=["metadata"])
    return True


def _release_shipping_notification_email(order_id: int) -> None:
    """Clear the shipping-notification reservation on permanent failure.

    Without this the flag outlives the send it was standing in for: the
    four attempts span ~35 minutes, and if the relay is down for all of
    them the order keeps ``shipping_notification_email_sent`` forever.
    The customer is never told the parcel shipped and never gets the
    tracking number, and re-saving the tracking in the admin is
    short-circuited by the same flag. The deferral paths above already
    take care NOT to reserve for exactly this reason.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if order is None or not order.metadata:
            return
        if (
            order.metadata.pop(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG, None)
            is not None
        ):
            order.save(update_fields=["metadata"])


def _shipped_with_tracking(order: Order) -> bool:
    return order.status == OrderStatus.SHIPPED and has_tracking_to_send(order)


def _keeps_shipping_notification_email(order_id: int) -> bool:
    """Whether a retry that found nothing to send, and holds the reservation
    of its first attempt, has an email to send after all; else the reservation
    is given back.

    Decided under the order's lock, which whoever writes a tracking number
    takes. A number written before this is the retry's to send: its own task
    found the reservation and stood down. One written after finds none."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order_id)
        if _shipped_with_tracking(order):
            return True
        _release_shipping_notification_email(order_id)
        return False


def _order_to_email(order_id: int) -> Order:
    return (
        Order.objects.select_related("user", "country", "region", "pay_way")
        .prefetch_related("items__product__translations")
        .get(id=order_id)
    )


@celery_app.task(
    name="order.tasks.send_shipping_notification_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_shipping_notification_email(self, order_id: int) -> bool:
    email_sent = False
    try:
        order = _order_to_email(order_id)

        # "Your order has shipped" must stay honest: it only goes out
        # once the parcel is genuinely in transit (status SHIPPED) AND we
        # have a tracking number to show. This task is dispatched from
        # two events — the moment tracking lands
        # (``order_shipment_dispatched``, which on a COD/online order
        # fires at voucher-mint while the order is still PROCESSING) and
        # the moment the order reaches SHIPPED (``order_status_changed``).
        # Whichever fires first finds the other condition unmet and
        # defers; the second one sends. Deferrals return ``True``
        # (success, no-op) so Celery doesn't retry, and — crucially — we
        # DON'T reserve the idempotency flag on a deferral, or the real
        # send would be permanently blocked. A retry holds the one its first
        # attempt took, and gives it back when it defers.
        if (
            self.request.retries > 0
            and not _shipped_with_tracking(order)
            and _keeps_shipping_notification_email(order_id)
        ):
            order = _order_to_email(order_id)

        if order.status != OrderStatus.SHIPPED.value:
            logger.debug(
                "Order #%s is %s, not SHIPPED yet — deferring shipped email",
                order_id,
                order.status,
            )
            return True

        if not has_tracking_to_send(order):
            logger.warning(
                "Order #%s reached SHIPPED without a tracking number to send "
                "(none, or a canceled voucher's) — deferring "
                "shipped email until tracking lands",
                order_id,
                extra={"order_id": order_id},
            )
            return True

        # Only reserve on the first attempt. Retries are expected to
        # re-send because the flag is held by this worker; releasing
        # on every retry would defeat idempotency, and re-checking
        # would block a legitimate retry after a transient failure.
        if (self.request.retries == 0) and (
            not _reserve_shipping_notification_email(order_id)
        ):
            logger.info(
                "Shipping notification email already sent (or reserved) "
                "for order #%s, skipping",
                order_id,
            )
            return True

        if not was_sent(send_email("order.shipped", order)):
            logger.info(
                "Shipping notification email for order #%s not sent: "
                "turned off",
                order_id,
            )
            return True
        email_sent = True

        logger.info(
            f"Shipping confirmation email sent for order #{order.id}",
            extra={
                "order_id": order.id,
                "tracking_number": order.tracking_number,
                "carrier": order.shipping_carrier,
            },
        )

        OrderHistory.log_note(
            order=order,
            note=f"Shipping confirmation email sent to {order.email} with "
            f"tracking number {order.tracking_number} via {order.shipping_carrier}",
        )

        return True

    except Order.DoesNotExist:
        logger.error(
            f"Could not send shipping confirmation email - Order #{order_id} not found",
            extra={"order_id": order_id},
        )
        return False

    except Exception as e:
        logger.error(
            f"Error sending shipping confirmation email for order #{order_id}: {e!s}",
            extra={"order_id": order_id, "error": str(e)},
        )

        if email_sent:
            # The message is already with the relay. Whatever failed
            # after it (the history note, the logging call) must not put
            # the customer through a second shipping notification email — the
            # reservation is only consulted on the first attempt, so a
            # retry here would send again, up to max_retries times.
            logger.error(
                "shipping notification email for order #%s was sent but the bookkeeping "
                "after it failed: %s",
                order_id,
                e,
                extra={"order_id": order_id, "error": str(e)},
            )
            return True

        if self.request.retries < self.max_retries:
            if is_permanent_failure(e):
                # ``MonitoredTask.retry`` raises it: this is the last attempt.
                _release_shipping_notification_email(order_id)
            raise self.retry(exc=e) from e

        # Unconditionally, NOT "if this attempt reserved": the slot is
        # claimed on attempt 0, so by the time control reaches here the
        # claim was made by an earlier attempt of this same run and a
        # per-attempt flag is always False. Guarding on one made the
        # release dead code and left the flag standing for a send that
        # never happened.
        _release_shipping_notification_email(order_id)
        return False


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
