"""Which of an order's emails the order as it is now still makes due.

Read when staff are offered an email again (``order.communications.send_again``)
and once more as its task takes it (``EmailClaim.take``): an order can be
canceled between the two.
"""

from __future__ import annotations

from django.db.models import QuerySet

from order.accounting.credit_allocation.reversals import reversed_of
from order.emails.context import STATUS_EMAIL_KEYS
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.confirmation import payment_went_through
from order.models import Order, PaymentTransaction, RetailCredit
from order.models.invoice import MyDataStatus
from pay_way.enum.settlement import PaySettlement


def confirmation_due(order: Order) -> bool:
    """An order that is placed and stands. One canceled, returned or paid back
    is not confirmed again: "we received your order, it is waiting for
    payment" would no longer be true."""
    if order.confirmed_at is None or order.status in (
        OrderStatus.CANCELED,
        OrderStatus.RETURNED,
        OrderStatus.REFUNDED,
    ):
        return False
    if (
        order.pay_way is not None
        and PaySettlement(order.pay_way.settlement) == PaySettlement.ONLINE
    ):
        return payment_went_through(order)
    return order.payment_status not in (
        PaymentStatus.REFUNDED,
        PaymentStatus.CANCELED,
    )


def told_status(order: Order) -> str | None:
    """The status whose email the order makes due: the one it is in, unless it
    got there without a word to the customer
    (``OrderLifecycleService.suppress_customer_status_notifications``). An
    order completed that way was told that it was delivered."""

    def quiet(status: str) -> bool:
        return bool((order.metadata or {}).get(f"suppress_status_ws_{status}"))

    if order.status not in STATUS_EMAIL_KEYS:
        return None
    if not quiet(order.status):
        return order.status
    if order.status == OrderStatus.COMPLETED and not quiet(
        OrderStatus.DELIVERED
    ):
        return OrderStatus.DELIVERED
    return None


def refund_stands(refund: PaymentTransaction) -> bool:
    """Whether the money of *refund* went back: a provider can report later
    that it failed."""
    return not reversed_of(refund)


def registered_credits() -> QuerySet[RetailCredit]:
    """The credit documents a customer may have: AADE holds them, and no
    cancel of them, or of the receipt they name, is open
    (``order.accounting.open_cancel``). A receipt set aside for its cancel has
    none (``receipt_rules.hold_receipt_for_cancel``)."""
    return RetailCredit.objects.filter(
        mydata_status=MyDataStatus.CONFIRMED,
        mydata_mark__isnull=False,
        mydata_cancel_unanswered_at__isnull=True,
        invoice__mydata_cancel_unanswered_at__isnull=True,
    )
