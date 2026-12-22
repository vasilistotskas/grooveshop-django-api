"""The orders that were never a purchase: canceled before anything was paid."""

from django.db.models import Q

from order.enum.status import OrderStatus, PaymentStatus


def closed_unpaid_q(prefix: str = "") -> Q:
    """Orders canceled with nothing paid for them. What such an order used
    up it gave back: its coupon's use does not count, and it is nobody's
    first order.

    A payment that lands after the cancel
    (``PaymentReviewService.record_payment_after_cancel``) does not change
    that: the order stays canceled and was never confirmed. ``prefix``
    reaches the order from a related model (``"order__"``).
    """
    return Q(**{f"{prefix}status": OrderStatus.CANCELED}) & (
        Q(**{f"{prefix}payment_status": PaymentStatus.CANCELED})
        | Q(**{f"{prefix}confirmed_at__isnull": True})
    )
