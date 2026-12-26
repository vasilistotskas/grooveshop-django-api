"""The "your order has shipped" email: when it is due, who has it to send, and
the task that sends it once."""

import logging

from django.db import transaction

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import is_permanent_failure
from emails import send as email_send
from order.enum.status import OrderStatus
from order.models import Order, OrderHistory
from shipping.services import ShippingService

logger = logging.getLogger(__name__)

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

        if not email_send.was_sent(
            email_send.send_email("order.shipped", order)
        ):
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
