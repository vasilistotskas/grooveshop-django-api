"""Bring the orders that were never paid in line with ``closed_unpaid_at``.

``Order.save`` stamps ``Order.closed_unpaid_at`` from now on, and
``PaymentLedger.refund_status`` keeps the payment status of an order whose
money was never collected. The release before did neither: giving back the gift
card or the points such an order was partly paid with moved its payment to
REFUNDED or PARTIALLY_REFUNDED. An order from then is read from what it still
holds, and one it cannot be read from is named, never guessed:

* one that closed unpaid gets the moment it did;
* one still open gets its payment back to PENDING, so that the courier's payout
  is recorded, or its parcel, if it comes back, closes it unpaid.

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
from pay_way.enum.settlement import PaySettlement

logger = logging.getLogger(__name__)

_REFUNDED = (PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED)
_CAME_BACK = frozenset({OrderStatus.RETURNED, OrderStatus.REFUNDED})


@dataclass
class ClosedUnpaid:
    """What the backfill found."""

    #: Order pk to the moment it closed unpaid.
    closed: dict[int, datetime] = field(default_factory=dict)
    #: Of those, the ones whose gift card or points were given back since:
    #: the turnover report had counted their sale again.
    miscounted: list[int] = field(default_factory=list)
    #: Open orders whose payment goes back to PENDING.
    reopened: list[int] = field(default_factory=list)
    #: Of those, the ones already delivered: the courier may have paid out
    #: while the platform could not record it.
    delivered: list[int] = field(default_factory=list)
    #: Orders nothing they hold decides.
    unclear: list[int] = field(default_factory=list)


def find_closed_unpaid(apps) -> ClosedUnpaid:
    """The orders to stamp, the payments to reopen, and the unclear ones.

    **Closed unpaid**: the payment is CANCELED. Only an unpaid order's payment
    is ever moved there (``Order.settle_unpaid_payment``), and the report took
    each of these sales back already, so none of its figures moves.

    **Counted again**: the payment reads refunded, the parcel came back, there
    was cash to collect, the ledger received nothing, and a refund onto gift
    cards and points settled. Unclear instead when something says the cash was
    taken although the ledger does not hold it: the order was marked paid
    (``payment_method``, which only ``Order.mark_as_paid`` writes), or the
    parcel was delivered before it came back. Unclear too with no such refund:
    a provider may have refunded an order from before the ledger.

    **Reopened**: the same, but the order is still open and was never marked
    paid, so its payment was PENDING before the refund. An online payment may
    have been FAILED or PROCESSING, so an online order is unclear.

    The moment is the last status change while the order is still in the
    status it closed with, else its first change into one in the history. One
    whose history does not say keeps the last status change, which is where the
    report had its reversal.
    """
    Order = apps.get_model("order", "Order")
    history = apps.get_model("order", "OrderHistory")._base_manager
    ledger = apps.get_model("order", "PaymentTransaction")._base_manager
    attempts = apps.get_model("order", "RefundAttempt")._base_manager

    moves = history.filter(order=OuterRef("pk"), change_type="STATUS")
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
            was_delivered=Exists(
                moves.filter(new_value__status=OrderStatus.DELIVERED)
            ),
            closed_at=Subquery(
                moves.filter(
                    new_value__status__in=sorted(PAYMENT_CLOSING_STATUSES)
                )
                .order_by("created_at")
                .values("created_at")[:1]
            ),
        )
        .filter(
            Q(payment_status=PaymentStatus.CANCELED)
            | Q(
                payment_status__in=_REFUNDED,
                amount_due__gt=0,
                received=False,
            )
        )
        .exclude(payment_status__in=_REFUNDED, status=OrderStatus.CANCELED)
        .order_by("pk")
        .values(
            "pk",
            "status",
            "payment_status",
            "payment_method",
            "pay_way__settlement",
            "status_updated_at",
            "closed_at",
            "given_back",
            "was_delivered",
        )
    )
    found = ClosedUnpaid()
    for row in rows:
        pk, status = row["pk"], row["status"]
        unpaid = row["payment_status"] == PaymentStatus.CANCELED
        marked_paid = bool(row["payment_method"])
        if unpaid or status in _CAME_BACK:
            moment = (
                row["status_updated_at"]
                if status in PAYMENT_CLOSING_STATUSES
                else row["closed_at"] or row["status_updated_at"]
            )
            certain = unpaid or (
                row["given_back"]
                and not marked_paid
                and not row["was_delivered"]
            )
            if moment is None or not certain:
                found.unclear.append(pk)
                continue
            found.closed[pk] = moment
            if not unpaid:
                found.miscounted.append(pk)
        elif row["given_back"] and not marked_paid:
            if row["pay_way__settlement"] in (None, PaySettlement.ONLINE):
                found.unclear.append(pk)
                continue
            found.reopened.append(pk)
            if row["was_delivered"] or status == OrderStatus.DELIVERED:
                found.delivered.append(pk)
    return found


def backfill_closed_unpaid(apps) -> ClosedUnpaid:
    """Write what :func:`find_closed_unpaid` found, and return it."""
    Order = apps.get_model("order", "Order")
    found = find_closed_unpaid(apps)
    for pk, moment in found.closed.items():
        Order._base_manager.filter(pk=pk, closed_unpaid_at__isnull=True).update(
            closed_unpaid_at=moment
        )
    Order._base_manager.filter(
        pk__in=found.reopened, payment_status__in=_REFUNDED
    ).update(payment_status=PaymentStatus.PENDING)
    if found.reopened:
        logger.warning(
            "Payments put back to pending, never collected: orders %s; "
            "delivered already, check the courier's payout: %s",
            found.reopened,
            found.delivered,
        )
    if found.unclear:
        logger.warning(
            "Orders that may never have been paid, left as they are: %s",
            found.unclear,
        )
    return found
