"""What keeps an order's books from being complete: claims still PENDING
that a source or a refund waits for, and money past the receipt that a
person has to look at.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from decimal import Decimal

from django.db.models import QuerySet, Sum
from django.utils import timezone
from django.utils.translation import gettext

from order.accounting.credit_allocation import allocation, room
from order.accounting.credit_allocation.allocation import Owing
from order.models import (
    CreditAllocation,
    Order,
    OrderHistory,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.payments.ledger_sums import ZERO
from order.payments.overcharge import Overcharge


def uncovered_orders() -> QuerySet[CreditAllocation]:
    """The allocations of sources whose books need a person: money that
    moved but that the receipt had no room to credit (``uncovered``: refunds
    past what the receipt holds), or a receipt left short by a refund the
    provider later reversed (``understated``). Each is for the store to look
    at until staff acknowledge it (:func:`acknowledge_uncovered`)."""
    return beyond_receipt_orders() | understated_orders()


def beyond_receipt_orders() -> QuerySet[CreditAllocation]:
    """The rows among :func:`uncovered_orders` whose money moved past what
    the receipt could credit, not yet acknowledged."""
    return CreditAllocation.objects.filter(
        uncovered__gt=0, uncovered_acknowledged_at__isnull=True
    )


def understated_orders() -> QuerySet[CreditAllocation]:
    """The rows among :func:`uncovered_orders` that leave the receipt short
    of goods the customer kept (a refund netted from it was reversed)."""
    return CreditAllocation.objects.filter(
        understated__gt=0, understated_acknowledged_at__isnull=True
    )


def acknowledge_uncovered(order: Order, *, user) -> int:
    """Staff have seen the money past *order*'s receipt, or the receipt
    short of goods the customer kept, and settled it with the accountant:
    each alert clears on its own timestamp. Returns how many sources it
    cleared; the order's history records who did it."""
    now = timezone.now()
    over = beyond_receipt_orders().filter(order=order)
    short = understated_orders().filter(order=order)
    totals = {
        "uncovered": over.aggregate(total=Sum("uncovered"))["total"],
        "understated": short.aggregate(total=Sum("understated"))["total"],
    }
    count = len(
        {
            *over.values_list("pk", flat=True),
            *short.values_list("pk", flat=True),
        }
    )
    over.update(uncovered_acknowledged_at=now)
    short.update(understated_acknowledged_at=now)
    if count and totals["uncovered"]:
        OrderHistory.log_note(
            order=order,
            note=gettext(
                "%(amount)s refunded beyond the receipt was acknowledged "
                "as handled outside the credit documents by %(who)s."
            )
            % {"amount": totals["uncovered"], "who": user},
        )
    if count and totals["understated"]:
        OrderHistory.log_note(
            order=order,
            note=gettext(
                "%(amount)s of goods the receipt is short of, after a "
                "refund was reversed, was acknowledged as corrected "
                "outside the receipt by %(who)s."
            )
            % {"amount": totals["understated"], "who": user},
        )
    return count


def _blocks(order: Order, owing: Owing, claim: RefundAttempt) -> bool:
    """Whether *claim* (PENDING) keeps *owing* undecided: whether releasing
    it alone, with no refund, would change what the source owes."""
    if claim.pk in owing.exclude:
        return False
    excess = ZERO
    if owing.has_excess:
        excess = Overcharge.refundable_excess(
            order, before=owing.before, exclude=owing.exclude
        )
        freed = Overcharge.refundable_excess(
            order,
            before=owing.before,
            exclude=(*owing.exclude, claim.pk),
        )
        if min(freed, owing.amount) > min(excess, owing.amount):
            return True
    owed = min(
        owing.amount - min(excess, owing.amount),
        owing.amount - owing.reversed_,
    )
    if owed <= 0 or not room.has_rates(order):
        return False
    return sum(
        room.allocate_pro_rata(order, owed, released=(claim.pk,)).values(), ZERO
    ) > sum(room.allocate_pro_rata(order, owed).values(), ZERO)


def room_blockers(
    order: Order,
    short: Callable[..., bool],
    *,
    exclude: Collection[int] = (),
) -> list[RefundAttempt]:
    """The claims still PENDING that a refund short of room waits for, or
    ``[]`` when it is a final refusal (it would not fit with every one of
    them released either). *short* says whether the refund is still short
    given :func:`room.headroom`'s ``settled_only`` / ``released`` keywords. A
    claim whose release alone makes it fit is named; when only several
    together do, every claim holding room is."""
    claims = list(
        RefundAttempt.objects.live()
        .filter(order=order)
        .exclude(pk__in=exclude)
        .order_by("pk")
    )
    if not claims or short(settled_only=True):
        return []
    alone = [c for c in claims if not short(released=(c.pk,))]
    if alone:
        return alone
    held = set(
        CreditAllocation.objects.counting()
        .filter(order=order, refund_attempt__in=claims)
        .values_list("refund_attempt", flat=True)
    )
    return [c for c in claims if c.pk in held]


def blocking_claims(order: Order) -> list[RefundAttempt]:
    """The refund claims still PENDING that keep a source of *order*
    undecided: a receipt deferred, a new refund refused. A claim that holds
    nothing a waiting source needs is not one."""
    waiting = allocation.owing_sources(order)
    if not waiting:
        return []
    return [
        claim
        for claim in RefundAttempt.objects.live()
        .filter(order=order)
        .order_by("pk")
        if any(_blocks(order, owing, claim) for owing in waiting)
    ]


def excess_holders(
    order: Order, amount: Decimal, *, exclude: Collection[int] = ()
) -> list[RefundAttempt]:
    """The PENDING provider claims that hold part of the order's duplicate
    payment that a refund of *amount* claimed now would take: releasing
    one alone would leave it more excess."""
    held = min(Overcharge.refundable_excess(order, exclude=exclude), amount)
    return [
        claim
        for claim in RefundAttempt.objects.live()
        .filter(order=order, kind=RefundAttemptKind.PROVIDER)
        .exclude(pk__in=exclude)
        .order_by("pk")
        if min(
            Overcharge.refundable_excess(order, exclude=(*exclude, claim.pk)),
            amount,
        )
        > held
    ]


def describe_blockers(
    order: Order, claims: Sequence[RefundAttempt] | None = None
) -> str:
    """The claims that block, in words, for a message to staff (*claims*, or
    those that keep a source of the order undecided)."""
    parts = [
        gettext("the %(kind)s refund of %(amount)s")
        % {
            "kind": (
                gettext("gift card and points")
                if claim.kind == RefundAttemptKind.STORED_VALUE
                else gettext("payment provider")
            ),
            "amount": claim.amount,
        }
        for claim in (blocking_claims(order) if claims is None else claims)
    ]
    return ", ".join(parts)
