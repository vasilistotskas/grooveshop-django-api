"""The room left on the receipt, per VAT rate, and what fits in it. These
only read.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q, QuerySet

from order.accounting.taxation import breakdown_by_rate, order_vat_lines
from order.checkout.discounts import allocate_capped
from order.models import (
    CreditAllocation,
    Invoice,
    Order,
    RetailCredit,
)
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import (
    RefundAttemptStatus,
)
from order.payments.ledger_sums import ZERO


def _base(order: Order) -> tuple[dict[Decimal, Decimal], Invoice | None]:
    """The gross per rate there is to credit, and the receipt row if any."""
    invoice = Invoice.objects.filter(order=order).first()
    if invoice is not None:
        rows = invoice.vat_breakdown
    else:
        try:
            rows = breakdown_by_rate(order_vat_lines(order))
        except ValueError:
            rows = []
    return {Decimal(r["rate"]): Decimal(r["gross"]) for r in rows}, invoice


def _credited(issued: QuerySet[RetailCredit]) -> Q:
    """Allocation rows whose source has one of the *issued* credits."""
    return (
        Exists(issued.filter(refund_attempt=OuterRef("refund_attempt")))
        | Exists(issued.filter(refund=OuterRef("refund")))
        | Exists(issued.filter(refund=OuterRef("refund_attempt__refund")))
        | Exists(issued.filter(chargeback=OuterRef("decision__chargeback")))
    )


def headroom(
    order: Order,
    *,
    settled_only: bool = False,
    released: Collection[int] = (),
) -> dict[Decimal, Decimal]:
    """The gross each VAT rate can still be credited. See the module doc.
    With *settled_only* the claims still PENDING hold nothing: the room
    there would be once each is resolved without a refund. *released* is
    the same for the named attempts alone."""
    left, invoice = _base(order)
    counting = CreditAllocation.objects.counting().filter(order=order)
    if settled_only:
        counting = counting.exclude(
            refund_attempt__status=RefundAttemptStatus.PENDING
        )
    if released:
        counting = counting.exclude(refund_attempt__in=released)
    issued = RetailCredit.objects.none()
    if invoice is not None:
        issued = RetailCredit.objects.filter(invoice=invoice).exclude(
            mydata_status=MyDataStatus.CANCELED
        )
        # What a credit holds is read off the document itself; the
        # allocation it was issued from has done its work.
        counting = counting.filter(
            Q(moved_at__isnull=True) | Q(moved_at__gte=invoice.created_at)
        ).exclude(_credited(issued))
    for row in counting:
        left[row.rate] = left.get(row.rate, ZERO) - Decimal(row.amount.amount)
    for credit in issued:
        for row in credit.vat_breakdown:
            rate = Decimal(row["rate"])
            left[rate] = left.get(rate, ZERO) - Decimal(row["gross"])
    return left


def allocate_pro_rata(
    order: Order,
    amount: Decimal,
    *,
    settled_only: bool = False,
    released: Collection[int] = (),
) -> dict[Decimal, Decimal]:
    """*amount* spread over the headroom, capped to it; the result sums to
    less than *amount* when the headroom cannot hold it all."""
    left = {
        rate: gross
        for rate, gross in headroom(
            order, settled_only=settled_only, released=released
        ).items()
        if gross > 0
    }
    if not left:
        return {}
    shares = allocate_capped(amount, left, left)
    return {rate: share for rate, share in shares.items() if share > 0}


def headroom_total(order: Order) -> Decimal:
    return sum((max(v, ZERO) for v in headroom(order).values()), ZERO)


def has_rates(order: Order) -> bool:
    """Whether there is anything to allocate against: an order without
    taxable lines (and no receipt) has no rates, and owes no credit."""
    return bool(_base(order)[0])


def first_short_rate(
    order: Order,
    wanted: Mapping[Decimal, Decimal],
    *,
    settled_only: bool = False,
    released: Collection[int] = (),
) -> tuple[Decimal, Decimal] | None:
    """The first VAT rate (highest first) whose headroom cannot hold the
    gross *wanted* at it, with what it can hold; ``None`` when every rate
    fits. A refund by lines needs each of its rates to fit: its credit
    document must carry exactly them. *settled_only* and *released* are
    :func:`headroom`'s: the room there would be with the claims still
    PENDING (or the named ones) resolved without a refund."""
    left = headroom(order, settled_only=settled_only, released=released)
    for rate in sorted(wanted, reverse=True):
        room = max(left.get(rate, ZERO), ZERO)
        if wanted[rate] > room:
            return rate, room
    return None
