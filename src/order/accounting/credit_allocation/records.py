"""The ``CreditAllocation`` rows of one source (``refund_attempt=``,
``refund=`` or ``decision=``): written, read, scaled and dropped.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from django.utils.translation import gettext
from djmoney.money import Money

from order.accounting.credit_allocation.pieces import Piece
from order.checkout.discounts import proportional_shares
from order.models import (
    CreditAllocation,
    Order,
    OrderHistory,
    PaymentTransaction,
)
from order.models.refund_attempt import (
    RefundAttempt,
)
from order.payments.ledger_sums import ZERO


def store(
    order: Order,
    pieces: Sequence[Piece],
    *,
    moved_at: datetime | None = None,
    nothing_owed: bool = False,
    uncovered: Decimal = ZERO,
    goods: Decimal | None = None,
    **source,
) -> None:
    """Write *pieces* as the allocation of one source (``refund_attempt=``,
    ``refund=`` or ``decision=``). *nothing_owed* says the source owes no
    credit at all: it is marked allocated by a row of amount zero.
    *uncovered* is the part the receipt had no room for, kept on the
    source's first row so the store can be told (:func:`blockers.uncovered_orders`).
    *goods* is what the source returned of goods before any reversal
    (``goods_claimed``, also on the first row): the pieces and the
    uncovered part when not given."""
    currency = order.amount_due.currency
    if goods is None:
        goods = sum((p.amount for p in pieces), ZERO) + uncovered
    if nothing_owed:
        CreditAllocation.objects.create(
            order=order,
            rate=ZERO,
            amount=Money(ZERO, currency),
            moved_at=moved_at,
            uncovered=uncovered,
            goods_claimed=goods,
            **source,
        )
        return
    CreditAllocation.objects.bulk_create(
        CreditAllocation(
            order=order,
            kind=piece.kind,
            item_id=piece.item_pk,
            rate=piece.rate,
            quantity=piece.quantity,
            amount=Money(piece.amount, currency),
            points=piece.points,
            line_claimed=piece.line_claimed,
            line_carried=piece.line_carried,
            moved_at=moved_at,
            uncovered=uncovered if i == 0 else ZERO,
            goods_claimed=goods if i == 0 else ZERO,
            **source,
        )
        for i, piece in enumerate(
            p for p in pieces if p.amount > 0 or p.points > 0
        )
    )


def note_uncovered(order: Order, *, held: Decimal, owed: Decimal) -> None:
    """Say in the order's history that the receipt covers only *held* of the
    *owed* that a refund or chargeback paid out."""
    OrderHistory.log_note(
        order=order,
        note=gettext(
            "The receipt holds %(held)s of the %(owed)s this refund or "
            "chargeback would credit: no credit document can be issued "
            "for the rest."
        )
        % {"held": held, "owed": owed},
    )


def allocation_of(**source) -> dict[Decimal, Decimal]:
    """The gross per rate stored for one source."""
    out: dict[Decimal, Decimal] = {}
    for row in CreditAllocation.objects.filter(amount__gt=0, **source):
        out[row.rate] = out.get(row.rate, ZERO) + Decimal(row.amount.amount)
    return out


def allocation_of_refund(refund: PaymentTransaction) -> dict[Decimal, Decimal]:
    """The allocation a booked refund's credit is issued from: its
    attempt's when an attempt claimed it, else its own."""
    attempt = RefundAttempt.objects.filter(refund=refund).first()
    if attempt is not None:
        return allocation_of(refund_attempt=attempt)
    return allocation_of(refund=refund)


def drop(**source) -> None:
    """Delete a source's allocation: it holds no room any more."""
    CreditAllocation.objects.filter(**source).delete()


def is_allocated(**source) -> bool:
    """Whether a source was allocated at all, even to nothing."""
    return CreditAllocation.objects.filter(**source).exists()


def is_refund_allocated(refund: PaymentTransaction) -> bool:
    """:func:`is_allocated` for the allocation a booked refund's credit is
    issued from (its attempt's when an attempt claimed it, else its own)."""
    attempt = RefundAttempt.objects.filter(refund=refund).first()
    if attempt is not None:
        return is_allocated(refund_attempt=attempt)
    return is_allocated(refund=refund)


def mark_moved(when: datetime, **source) -> None:
    CreditAllocation.objects.filter(**source).update(moved_at=when)


def scale(returned: Decimal, **source) -> None:
    """Make a source's rows total *returned* (less than they do): in
    proportion, rows left with nothing deleted. What was claimed and not
    returned is not held back any more. A source left with nothing at all
    keeps one row of amount zero: it was decided, and owes nothing. What no
    credit could cover (``uncovered``) follows what stands: at most what
    stands less what the rows hold now, never negative."""
    rows = list(CreditAllocation.objects.filter(**source).order_by("pk"))
    claimed = sum((Decimal(r.amount.amount) for r in rows), ZERO)
    if not rows:
        return
    uncovered = sum((r.uncovered for r in rows), ZERO)
    goods = sum((r.goods_claimed for r in rows), ZERO)
    if returned < claimed:
        shares = (
            proportional_shares(
                returned, {r.pk: Decimal(r.amount.amount) for r in rows}
            )
            if returned > 0
            else {}
        )
        for row in rows:
            share = shares.get(row.pk, ZERO)
            if share > 0:
                row.amount = Money(share, row.amount.currency)
                row.save(update_fields=["amount", "amount_currency"])
            elif row.points > 0:
                # No room left, but the line keeps the value it had back.
                row.amount = Money(ZERO, row.amount.currency)
                row.save(update_fields=["amount", "amount_currency"])
            else:
                row.delete()
        # The goods the source claimed stay on its first row left.
        left = CreditAllocation.objects.filter(**source).order_by("pk")
        first_left = left.first()
        if first_left is None:
            first = rows[0]
            store(
                first.order,
                [],
                moved_at=first.moved_at,
                nothing_owed=True,
                goods=goods,
                **source,
            )
            return
        left.update(goods_claimed=ZERO)
        CreditAllocation.objects.filter(pk=first_left.pk).update(
            goods_claimed=goods
        )
    if uncovered <= 0:
        return
    held = min(returned, claimed)
    stands = min(uncovered, max(returned - held, ZERO))
    kept = CreditAllocation.objects.filter(**source).order_by("pk")
    kept.update(uncovered=ZERO)
    first_kept = kept.first()
    if first_kept is not None and stands > 0:
        CreditAllocation.objects.filter(pk=first_kept.pk).update(
            uncovered=stands
        )


def scale_points(returned: Decimal, **source) -> None:
    """Make the points a source's rows carry total *returned* (less than
    they do), in proportion: what was claimed as points and not returned is
    not held back for its lines any more. A row left with neither room nor
    points is deleted; a source left with no row at all keeps one row of
    amount zero, so that it stays decided and owes nothing."""
    rows = list(
        CreditAllocation.objects.filter(points__gt=0, **source).order_by("pk")
    )
    claimed = sum((r.points for r in rows), ZERO)
    if not rows or returned >= claimed:
        return
    shares = (
        proportional_shares(returned, {r.pk: r.points for r in rows})
        if returned > 0
        else {}
    )
    for row in rows:
        CreditAllocation.objects.filter(pk=row.pk).update(
            points=shares.get(row.pk, ZERO)
        )
    for row in CreditAllocation.objects.filter(
        amount=0, points=0, **source
    ).exclude(item__isnull=True):
        row.delete()
    if not CreditAllocation.objects.filter(**source).exists():
        first = rows[0]
        store(
            first.order,
            [],
            moved_at=first.moved_at,
            nothing_owed=True,
            goods=ZERO,
            **source,
        )


def link_attempt(attempt: RefundAttempt, refund: PaymentTransaction) -> None:
    """The ledger refund *refund* answers *attempt*: the attempt's own
    allocation is the refund's (scaled to what really moved), so the
    allocation the refund got when it was booked unclaimed is dropped."""
    CreditAllocation.objects.filter(refund=refund).delete()
    scale(Decimal(refund.amount.amount), refund_attempt=attempt)
    mark_moved(refund.created_at, refund_attempt=attempt)
    rows = CreditAllocation.objects.filter(refund_attempt=attempt)
    uncovered = sum((row.uncovered for row in rows), ZERO)
    if uncovered > 0:
        held = sum((Decimal(row.amount.amount) for row in rows), ZERO)
        note_uncovered(refund.order, held=held, owed=held + uncovered)
