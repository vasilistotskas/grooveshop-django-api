"""The orders that were never a purchase: canceled before anything was paid."""

from django.db.models import Q

from order.enum.status import CHARGED_PAYMENT_STATUSES, OrderStatus
from order.models.order import (
    PAID_BEFORE_CANCEL_KEY,
    PAYMENTS_AFTER_CANCEL_KEY,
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
