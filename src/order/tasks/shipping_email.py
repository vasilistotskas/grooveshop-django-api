"""The "your order has shipped" email: when it is due, who has it to send, and
the task that sends it once."""

import logging

from django.db import transaction

from core import celery_app
from core.monitored_task import MonitoredTask
from emails import send as email_send
from order.communications.email_claim import SENT, EmailClaim, OrderMark
from order.enum.status import OrderStatus
from order.models import Order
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


def shipping_email_due(order: Order) -> bool:
    """Whether the parcel is on its way with a number to show."""
    return order.status == OrderStatus.SHIPPED and has_tracking_to_send(order)


def shipping_email_settled(order: Order) -> bool:
    """Whether the email went out, or was due while the store had it turned
    off. One a task is still sending, or waits to retry, is neither, unless it
    did before staff asked for it again."""
    mark = OrderMark(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG, pk=order.pk)
    return mark.read(order) is SENT or mark.was_sent_before(order)


def shipped_email_waits(order: Order) -> bool:
    """Whether *order* left the store and its customer has not been told:
    :func:`send_shipping_notification_email` waits for its tracking
    (:func:`has_tracking_to_send`)."""
    return (
        order.status == OrderStatus.SHIPPED
        and not shipping_email_settled(order)
        and not has_tracking_to_send(order)
    )


def _taken_if_due(claim: EmailClaim, order_id: int) -> Order | None:
    """The order as the email shows it, when it is due and *claim* has it.

    "Your order has shipped" must stay honest: it only goes out once the
    parcel is genuinely in transit (status SHIPPED) and there is a tracking
    number to show. The task is queued by two events, the tracking landing
    (``order_shipment_dispatched``, at voucher-mint on a usual order, which is
    still PROCESSING then) and the order reaching SHIPPED
    (``order_status_changed``). The first to run finds the other condition
    unmet, and leaves the email to the second.

    Judged under the order's lock, which whoever writes a tracking number
    takes. A number written before this is sent now, also when its own task
    stood down because this one, waiting for a retry, had the email. One
    written after finds the email nobody's.
    """
    with transaction.atomic():
        # The order alone: a lock is never taken through a join
        # (``shipping.locks``).
        order = Order.objects.select_for_update().get(id=order_id)
        if shipping_email_due(order):
            return claim.take()
        claim.not_due()
    if order.status != OrderStatus.SHIPPED:
        logger.debug(
            "Order #%s is not SHIPPED yet — deferring shipped email", order_id
        )
    else:
        logger.warning(
            "Order #%s reached SHIPPED without a tracking number to send "
            "(none, or a canceled voucher's) — deferring "
            "shipped email until tracking lands",
            order_id,
            extra={"order_id": order_id},
        )
    return None


@celery_app.task(
    name="order.tasks.send_shipping_notification_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    default_retry_delay=300,
)
def send_shipping_notification_email(
    self, order_id: int, asked_for: str = ""
) -> bool:
    """Send the shipping email once it is due (:func:`_taken_if_due`), and once
    more each time staff ask for it (*asked_for*,
    ``order.communications.send_again``)."""
    claim = EmailClaim(
        self,
        OrderMark(SHIPPING_NOTIFICATION_EMAIL_SENT_FLAG, pk=order_id),
        email_type="order.shipped",
        about=f"shipping email of order #{order_id}",
        asked_for=asked_for,
        due=shipping_email_due,
    )
    try:
        order = _taken_if_due(claim, order_id)
        if order is None:
            return True

        if not claim.settle(
            email_send.send_email("order.shipped", order, again=claim.again),
            lambda to: (
                f"Shipping confirmation email sent to {to} with tracking "
                f"number {order.tracking_number} via {order.shipping_carrier}"
            ),
        ):
            return True

        logger.info(
            f"Shipping confirmation email sent for order #{order.id}",
            extra={
                "order_id": order.id,
                "tracking_number": order.tracking_number,
                "carrier": order.shipping_carrier,
            },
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
        return claim.failed(e)
