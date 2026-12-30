"""The orders that closed with nothing paid for them."""

from __future__ import annotations

from datetime import datetime

from django.db.models import Q

from order.enum.status import CHARGED_PAYMENT_STATUSES, OrderStatus
from order.models.order import (
    PAID_BEFORE_CANCEL_KEY,
    PAYMENTS_AFTER_CANCEL_KEY,
    Order,
)


def had_closed_unpaid(order: Order, by: datetime | None = None) -> bool:
    """Whether *order* had closed unpaid (``Order.closed_unpaid_at``) *by*
    that moment (``None``: now).

    From then on it is for nothing: its whole receipt is credited for the
    close (``CreditReason.SETTLEMENT``) and its sale is out of the turnover.
    So money that comes later is owed back, and giving it, or a gift card,
    back owes no credit of its own.

    Not one whose customer kept the goods (``Order.sale_restored_at``): it is
    for its sale again, and whatever went back meanwhile was of that sale.
    """
    closed = order.closed_unpaid_at
    return (
        closed is not None
        and order.sale_restored_at is None
        and (by is None or closed <= by)
    )


def closed_unpaid_q(prefix: str = "") -> Q:
    """Orders canceled with nothing paid for them. What such an order used
    up it gave back: its coupon's use does not count, and it is nobody's
    first order.

    Read from what was paid, never from ``confirmed_at``: an order can have
    been paid without being announced. No money was ever taken, or the only
    money came after the cancel, which does not make it a purchase
    (``PaymentReviewService.record_payment_after_cancel`` lists it, and says
    when the order had been paid before). ``prefix`` reaches the order from a
    related model (``"order__"``).
    """
    return Q(**{f"{prefix}status": OrderStatus.CANCELED}) & (
        ~Q(**{f"{prefix}payment_status__in": sorted(CHARGED_PAYMENT_STATUSES)})
        | (
            Q(**{f"{prefix}metadata__has_key": PAYMENTS_AFTER_CANCEL_KEY})
            & ~Q(
                **{
                    f"{prefix}metadata__contains": {
                        PAYMENTS_AFTER_CANCEL_KEY: [
                            {PAID_BEFORE_CANCEL_KEY: True}
                        ]
                    }
                }
            )
        )
    )
