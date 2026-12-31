"""Deciding the sources that owe a credit and have no claim of their own
(``allocate_order``).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.db.models import F, OuterRef, Q, Subquery
from django.utils.translation import gettext

from order.accounting.credit_allocation import records, reversals, room
from order.accounting.credit_allocation.pieces import Piece, pieces_of
from order.closed_unpaid import had_closed_unpaid
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    ChargebackDecision,
    Invoice,
    Order,
    OrderHistory,
    PaymentTransaction,
)
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.payments.ledger_sums import ZERO
from order.payments.overcharge import Cut, Overcharge
from order.payments.stored_value import StoredValues


def allocate_source(
    order: Order,
    amount: Decimal,
    *,
    moved_at: datetime | None,
    excess: Decimal,
    excess_if_claims_fail: Decimal,
    sale_left: Decimal,
    reversed_: Decimal = ZERO,
    **source,
) -> bool:
    """Allocate a source that was booked without a claim (a provider's
    webhook refund, a returned chargeback), pro rata over the headroom now.
    The one writer for money nobody claimed; :func:`allocate_order` is its
    one caller.

    *excess* of *amount* is money above the sale (:func:`excess_of`: a
    duplicate payment given back) and owes nothing. *amount* is what
    was booked; *reversed_* is what the provider reported failed of it. A
    reversal comes off the duplicate part first, exactly as
    :func:`records.scale` does for a source decided before it was reversed, so the
    source owes the same whenever it is decided: its goods part, at most
    what stands. *sale_left* (:func:`sale_left_of`) is how much of the sale
    there was to give back: the receipt is asked for no more than that, and
    the rest is ``uncovered``, the store's loss.

    What a source owes depends on two things a claim still PENDING holds
    back: the room on the receipt and the duplicate-payment excess. Both
    follow ONE rule. What settled sources and issued credits took is final:
    the source is cut to what fits (a source that owes nothing, or whose
    receipt has no taxable room, gets one row of amount zero), the part no
    credit can cover is kept on the row (``uncovered``) and the order's
    history says so ONCE, here. But when the PENDING claims decide the
    outcome (more room, or another excess, if they were all released) the
    source gets NO row, which says "not decided yet", and the call returns
    ``False``; it is decided once those claims resolve. *excess_if_claims_fail*
    is the excess with no claim holding any; only the part of it this
    source can take counts, so a claim that holds excess the source would
    not take anyway never makes it wait. Returns whether the source was
    decided.
    """
    if min(excess_if_claims_fail, amount) != min(excess, amount):
        return False
    goods = amount - min(excess, amount)
    owed = min(goods, amount - reversed_)
    taxable = room.has_rates(order)
    pieces: list[Piece] = []
    creditable = min(owed, sale_left)
    if creditable > 0 and taxable:
        fit = room.allocate_pro_rata(order, creditable)
        held = sum(fit.values(), ZERO)
        if held < creditable and (
            sum(
                room.allocate_pro_rata(
                    order, creditable, settled_only=True
                ).values()
            )
            > held
        ):
            return False
        pieces = pieces_of(fit)
    held = sum((p.amount for p in pieces), ZERO)
    uncovered = owed - held if taxable and held < owed else ZERO
    records.store(
        order,
        pieces,
        moved_at=moved_at,
        nothing_owed=not pieces,
        uncovered=uncovered,
        goods=goods if taxable else ZERO,
        **source,
    )
    if uncovered > 0:
        OrderHistory.log_note(
            order=order,
            note=gettext(
                "The receipt holds %(held)s of the %(owed)s this refund or "
                "chargeback would credit: no credit document can be issued "
                "for the rest."
            )
            % {"held": held, "owed": owed},
        )
    return True


@dataclass(frozen=True)
class Owing:
    """A source of credit with no allocation. *before* is the cut the
    duplicate-payment excess of a refund is read at (``None``: now), *exclude*
    the attempts whose own claim is not held against it."""

    order_id: int
    moment: datetime | None
    rank: str
    source: dict
    amount: Decimal
    before: Cut | None = None
    exclude: tuple[int, ...] = ()
    reversed_: Decimal = ZERO


def excess_of(
    order: Order,
    owing: Owing,
    *,
    released: Collection[int] = (),
    claims_hold: bool = True,
) -> Decimal:
    """What of *owing* is money above the sale of *order*, and owes no credit:
    the one place that says it, whatever the source is. With *released* (some
    PENDING claims) or without *claims_hold* (all of them), what it would be
    if those were released without a refund."""
    decision = owing.source.get("decision")
    if decision is not None:
        return Overcharge.excess_of_dispute(
            order, decision, exclude=released, claims_hold=claims_hold
        )
    attempt = owing.source.get("refund_attempt")
    if attempt is not None and attempt.kind == RefundAttemptKind.STORED_VALUE:
        # A gift card gives no duplicate payment back, but the close of an
        # unpaid order credits the whole receipt.
        return owing.amount if had_closed_unpaid(order, owing.moment) else ZERO
    return Overcharge.refundable_excess(
        order,
        before=owing.before,
        exclude=(*owing.exclude, *released),
        claims_hold=claims_hold,
    )


def sale_left_of(order: Order, owing: Owing) -> Decimal:
    """How much of the sale of *order* there was for *owing* to give back
    (``Overcharge.sale_left``). A gift card's value is payment of its own,
    beside the provider's money: the receipt's room is its only limit."""
    attempt = owing.source.get("refund_attempt")
    if attempt is not None and attempt.kind == RefundAttemptKind.STORED_VALUE:
        return owing.amount
    return Overcharge.sale_left(
        order,
        before=owing.before,
        decision=owing.source.get("decision"),
        exclude=owing.exclude,
    )


def _receipt_since(order: str) -> Subquery:
    """When the receipt in force of the row's order (*order*, the lookup that
    leads to it) was created."""
    return Subquery(
        Invoice.objects.in_force()
        .filter(order=OuterRef(order))
        .values("created_at")[:1]
    )


def owing_sources(order: Order | None = None) -> list[Owing]:
    """Every source that owes a credit and has no allocation (of one
    *order*, or of all), as the live models say. A source whose money moved
    before its order's receipt is netted by the receipt and owes none."""
    scope = {"order": order} if order is not None else {}
    out: list[Owing] = []
    for refund in PaymentTransaction.objects.annotate(
        receipt_at=_receipt_since("order")
    ).filter(
        Q(receipt_at__isnull=True) | Q(created_at__gte=F("receipt_at")),
        kind=PaymentTransactionKind.REFUND,
        attempt__isnull=True,
        credit_document__isnull=True,
        allocations__isnull=True,
        **scope,
    ):
        failed = reversals.reversed_of(refund)
        if Decimal(refund.amount.amount) - failed > 0:
            out.append(
                Owing(
                    refund.order_id,
                    refund.created_at,
                    "r",
                    {"refund": refund},
                    Decimal(refund.amount.amount),
                    before=Cut.at(refund),
                    reversed_=failed,
                )
            )
    attempts = (
        RefundAttempt.objects.annotate(receipt_at=_receipt_since("order"))
        .filter(
            # No refund yet: only a claim still in flight holds room. A
            # SETTLED attempt without one answered a refund another attempt
            # owns and holds nothing.
            Q(refund__isnull=True, status=RefundAttemptStatus.PENDING)
            | Q(
                refund__isnull=False,
                refund__credit_document__isnull=True,
            )
            & (
                Q(receipt_at__isnull=True)
                | Q(refund__created_at__gte=F("receipt_at"))
            ),
            kind=RefundAttemptKind.PROVIDER,
            credit_document__isnull=True,
            allocations__isnull=True,
            **scope,
        )
        .exclude(status=RefundAttemptStatus.DECLINED)
        .select_related("refund")
    )
    for attempt in attempts:
        refund = attempt.refund
        amount = Decimal((refund or attempt).amount.amount)
        failed = reversals.reversed_of(refund) if refund else ZERO
        if amount - failed > 0:
            out.append(
                Owing(
                    attempt.order_id,
                    refund.created_at if refund else None,
                    "a",
                    {"refund_attempt": attempt},
                    amount,
                    before=Cut.at(refund) if refund else None,
                    exclude=(attempt.pk,),
                    reversed_=failed,
                )
            )
    # A gift card return booked without an allocation (the previous
    # release serving after the migration): what it put back onto cards is
    # payment the receipt holds. One that moved before an existing receipt
    # is netted by it and owes none, like every other source.
    receipts = dict(
        Invoice.objects.in_force()
        .filter(**scope)
        .values_list("order_id", "created_at")
    )
    for attempt in RefundAttempt.objects.filter(
        kind=RefundAttemptKind.STORED_VALUE,
        status=RefundAttemptStatus.SETTLED,
        credit_document__isnull=True,
        allocations__isnull=True,
        **scope,
    ):
        amount = StoredValues.stored_gift_card_returned_by(attempt)
        moment = StoredValues.stored_returned_at(attempt)
        receipt_at = receipts.get(attempt.order_id)
        if amount <= 0 or (
            receipt_at is not None and (moment is None or moment < receipt_at)
        ):
            continue
        out.append(
            Owing(
                attempt.order_id,
                moment,
                "a",
                {"refund_attempt": attempt},
                amount,
            )
        )
    decisions = (
        ChargebackDecision.objects.annotate(
            receipt_at=_receipt_since("chargeback__order")
        )
        .filter(
            Q(receipt_at__isnull=True) | Q(decided_at__gte=F("receipt_at")),
            goods_returned=True,
            chargeback__chargeback_credit__isnull=True,
            allocations__isnull=True,
            **{f"chargeback__{key}": value for key, value in scope.items()},
        )
        .select_related("chargeback")
        # Several decided at once are taken in the order of their disputes.
        .order_by("chargeback__created_at", "chargeback__pk")
    )
    for decision in decisions:
        out.append(
            Owing(
                decision.chargeback.order_id,
                decision.decided_at,
                "d",
                {"decision": decision},
                Decimal(decision.chargeback.amount.amount),
            )
        )
    return out


def allocate_order(order: Order) -> int:
    """Decide every source of *order* that has no allocation yet, oldest
    first, each over what the ones before it left. The caller holds the
    order's row lock, and the sources are read inside it.

    The write paths that read allocations call this first (the receipt, a
    new claim, the credit documents, a booked refund; a chargeback decision
    calls it once it has changed its decisions), so the allocation never
    depends on which of them ran first: what a release that did not know
    about allocations booked, or what a failure left, is allocated before
    anything else reads or takes the room. A read path (a specimen render)
    never calls it; the admin "Issue receipt" calls it through
    ``receipt_rules.receipt_blockers``, under the order lock. Returns how many
    sources were decided. A
    write path issues the credits itself (or its caller does, once the money
    is booked); the periodic task asks for them
    (``order.accounting.credit_allocation_backfill``), so a source decided on an order
    that already has a receipt is credited then.

    Sources are decided strictly oldest first, and the first one that
    cannot be decided yet (:func:`allocate_source`: a claim still PENDING
    holds the room or the excess it needs) stops the run: a younger source
    never takes room an older one waits for, and the order of decisions is
    the order of the money, whatever the order the claims resolve in. The
    cost is that a younger source waits too, until the claim resolves and
    the next run decides both.
    """
    done = 0
    pending = sorted(
        owing_sources(order),
        key=lambda o: (o.moment is None, o.moment, o.rank),
    )
    for owing in pending:
        if not allocate_source(
            order,
            owing.amount,
            moved_at=owing.moment,
            excess=excess_of(order, owing),
            excess_if_claims_fail=excess_of(order, owing, claims_hold=False),
            sale_left=sale_left_of(order, owing),
            reversed_=owing.reversed_,
            **owing.source,
        ):
            break
        done += 1
    if done:
        # What the order is still for moved with the goods just decided.
        newest = (
            PaymentTransaction.objects.filter(order=order)
            .order_by("created_at", "pk")
            .last()
        )
        if newest is not None:
            Overcharge.sync_overcharge(order, newest)
    return done


def undecided(order: Order) -> bool:
    """Whether *order* still has a source that owes a credit and has no
    allocation. After :func:`allocate_order` ran, that is exactly a source
    waiting for a claim still PENDING: nothing may rely on the order's
    books being complete (a receipt, the settlement credit, a new claim)
    until it resolves."""
    return bool(owing_sources(order))
