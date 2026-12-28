"""Cash on delivery that a courier took from a customer and the store has not
got: one list for every courier.

A courier of ours that pays out later says itself which parcels it delivered
for cash and has not paid out (``ShippingCarrierInterface.cash_not_paid_out_q``).
Of any other parcel (another courier company's, the store's own driver's, one
of ours that nobody reported on) the order is all there is to go by: it was
delivered, it is paid on delivery, and its payment is still open.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone

from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from shipping.services import ShippingService


def payout_due_before(now: datetime | None = None) -> datetime:
    """Cash collected before this moment should have reached the store: a
    payout takes ``ACS_COD_REMITTANCE_ALERT_DAYS`` days at most."""
    return (now or timezone.now()) - timedelta(
        days=settings.ACS_COD_REMITTANCE_ALERT_DAYS
    )


def orders_without_their_cash(now: datetime | None = None) -> QuerySet[Order]:
    """The orders whose cash is overdue, each once: what the dashboard counts
    and the order list's filter shows."""
    before = payout_due_before(now)
    return Order.objects.filter(
        Q(
            status=OrderStatus.DELIVERED,
            status_updated_at__lt=before,
            payment_status=PaymentStatus.PENDING,
            pay_way__settlement__in=PaySettlement.collected_on_delivery(),
        )
        | ShippingService.cash_not_paid_out_q(before)
    )
