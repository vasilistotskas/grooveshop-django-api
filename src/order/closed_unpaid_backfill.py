"""Fill ``Order.closed_unpaid_at`` for the orders that closed before it.

``Order.save`` stamps it from now on. An order from before is read from what
it still holds, and one it cannot be read from is named, never guessed.

The migration registry comes in as an argument, as in ``order.vat_snapshot``:
the data migration hands over its historical models, ``manage.py
backfill_closed_unpaid`` the live ones. Idempotent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from django.db.models import Exists, OuterRef, Q, Subquery

from order.enum.status import (
    PAYMENT_CLOSING_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.models.refund_attempt import RefundAttemptKind, RefundAttemptStatus
from order.payments.ledger_sums import RECEIPT_KINDS

logger = logging.getLogger(__name__)


@dataclass
class ClosedUnpaid:
    """What the backfill found."""

    #: Order pk to the moment it closed.
    closed: dict[int, datetime] = field(default_factory=dict)
    #: Of those, the ones whose gift card or points were given back since:
    #: the turnover report had counted their sale again.
    miscounted: list[int] = field(default_factory=list)
    #: Orders that may have closed unpaid, which nothing they hold decides.
    unclear: list[int] = field(default_factory=list)


def find_closed_unpaid(apps) -> ClosedUnpaid:
    """The orders with no ``closed_unpaid_at`` that closed unpaid.

    An order closed unpaid when its payment is CANCELED. A gift card or
    points given back since moved that to REFUNDED or PARTIALLY_REFUNDED
    (``PaymentLedger.refund_status`` keeps it now), so a parcel that came
    back is one too when it had cash to collect, the ledger received nothing,
    and a refund onto gift cards and points settled. The same with no such
    refund is unclear: an order from before the ledger can have been refunded
    by its provider.

    The moment is the last status change while the order is still in the
    status it closed with, else its first change into one in the history. One
    whose history does not say keeps the last status change, which is where the
    report had its reversal.
    """
    Order = apps.get_model("order", "Order")
    history = apps.get_model("order", "OrderHistory")._base_manager
    ledger = apps.get_model("order", "PaymentTransaction")._base_manager
    attempts = apps.get_model("order", "RefundAttempt")._base_manager

    refunded = Q(
        payment_status__in=(
            PaymentStatus.REFUNDED,
            PaymentStatus.PARTIALLY_REFUNDED,
        ),
        status__in=(OrderStatus.RETURNED, OrderStatus.REFUNDED),
        amount_due__gt=0,
        received=False,
    )
    rows = (
        Order._base_manager.filter(closed_unpaid_at__isnull=True)
        .annotate(
            received=Exists(
                ledger.filter(order=OuterRef("pk"), kind__in=RECEIPT_KINDS)
            ),
            given_back=Exists(
                attempts.filter(
                    order=OuterRef("pk"),
                    kind=RefundAttemptKind.STORED_VALUE,
                    status=RefundAttemptStatus.SETTLED,
                )
            ),
            closed_at=Subquery(
                history.filter(
                    order=OuterRef("pk"),
                    change_type="STATUS",
                    new_value__status__in=sorted(PAYMENT_CLOSING_STATUSES),
                )
                .order_by("created_at")
                .values("created_at")[:1]
            ),
        )
        .filter(Q(payment_status=PaymentStatus.CANCELED) | refunded)
        .order_by("pk")
        .values_list(
            "pk",
            "status",
            "payment_status",
            "status_updated_at",
            "closed_at",
            "given_back",
        )
    )
    found = ClosedUnpaid()
    for pk, status, payment_status, updated_at, closed_at, given_back in rows:
        unpaid = payment_status == PaymentStatus.CANCELED
        moment = (
            updated_at
            if status in PAYMENT_CLOSING_STATUSES
            else closed_at or updated_at
        )
        if moment is None or not (unpaid or given_back):
            found.unclear.append(pk)
            continue
        found.closed[pk] = moment
        if not unpaid:
            found.miscounted.append(pk)
    return found


def backfill_closed_unpaid(apps) -> ClosedUnpaid:
    """Stamp what :func:`find_closed_unpaid` found, and return it."""
    Order = apps.get_model("order", "Order")
    found = find_closed_unpaid(apps)
    for pk, moment in found.closed.items():
        Order._base_manager.filter(pk=pk, closed_unpaid_at__isnull=True).update(
            closed_unpaid_at=moment
        )
    if found.unclear:
        logger.warning(
            "Orders that may have closed unpaid, left as they are: %s",
            found.unclear,
        )
    return found
