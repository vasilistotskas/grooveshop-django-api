"""Take back a return that never was: the courier reported a parcel as late,
the order was returned for it, and then the parcel was delivered (#1482).

Nothing else takes an order out of RETURNED (``ALLOWED_TRANSITIONS``), and
nothing should: this is for ``manage.py repair_early_returns`` alone.
"""

from __future__ import annotations

from django.utils import timezone

from order.closed_unpaid import had_closed_unpaid
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import RefundAttempt
from order.models.retail_credit import RetailCredit
from order.models.return_receipt import ReturnReceipt
from order.payments.overcharge import Overcharge

_GIVEN_BACK = (
    PaymentTransactionKind.REFUND,
    PaymentTransactionKind.CHARGEBACK,
)


def why_it_stands(order: Order) -> str | None:
    """Why the return of *order*, locked by the caller, is not taken back
    although its parcel was delivered, or ``None``.

    Each is something that was done because of the return. Whether it was right
    is for a person to say, and it has to be undone first.
    """
    if RetailCredit.objects.filter(order=order).exists():
        # The sale is out of the turnover for it, and needs a new receipt.
        return "its receipt was credited, so the sale needs a new one (#1488)"
    if ReturnReceipt.objects.live().filter(order=order).exists():
        return "a return receipt was issued for its parcel"
    if (
        PaymentTransaction.objects.filter(
            order=order, kind__in=_GIVEN_BACK
        ).exists()
        or RefundAttempt.objects.filter(order=order).exists()
    ):
        return "something that was paid for it was given back"
    if order.items.filter(refunded_quantity__gt=0).exists():
        return "units of it were put back in stock: see where the goods are"
    return None


def take_back(order: Order) -> None:
    """Make *order*, locked by the caller, DELIVERED again, waiting for its
    money if it had closed unpaid. What follows a delivery (its cash, the step
    to COMPLETED, the points) is the caller's, by the ordinary path.

    * **The sale** counts again in the month it shipped:
      ``closed_unpaid_at`` was the reversal of it.
    * **Money booked since the close** was owed back, and is the order's own
      again (``Overcharge``).
    * **The customer hears nothing**: no status email, no message, and no
      reminder to review, days after goods they have had for long. Their
      period of withdrawal runs from now, because the order took no statement
      while it stood as returned (``order.withdrawals.service``).
    * **Stock and the coupon** have nothing to set right: a return puts no
      unit back by itself, and only a canceled order gives its coupon's use
      back (``closed_unpaid_q``).
    """
    OrderLifecycleService.suppress_customer_status_notifications(
        order, OrderStatus.DELIVERED
    )
    order.status = OrderStatus.DELIVERED
    order.review_request_sent_at = timezone.now()
    fields = ["status", "review_request_sent_at"]
    if had_closed_unpaid(order):
        order.payment_status = PaymentStatus.PENDING
        order.closed_unpaid_at = None
        fields += ["payment_status", "closed_unpaid_at"]
    order.save(update_fields=fields)
    booked = (
        PaymentTransaction.objects.filter(order=order).order_by("pk").last()
    )
    if booked is not None:
        Overcharge.sync_overcharge(order, booked)
