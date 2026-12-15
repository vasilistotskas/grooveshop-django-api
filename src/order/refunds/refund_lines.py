"""A refund by lines: what chosen order lines (and the shipping) are worth,
at the figures the order froze, split by VAT rate.

A goods line is worth its ``price`` x ``quantity`` less its snapshotted
``discount_allocation`` (``order.checkout.discounts.discounted_line_gross``), at its
snapshotted ``vat_rate``: the same number the receipt was built from, so a
credit of it lands on the rate the receipt holds it under. Units are priced
cumulatively (the value of the first *k* units is the line's value x k / n,
to the cent, the last unit taking what is left), so refunding a line in
several steps adds up to exactly the line and never a cent more.

**What a line has had back is its VALUE**, read from the credit allocations
the lines' own claims stored
(``order.accounting.credit_allocation``: rows with an ``item``, or of kind shipping).
A source that holds room holds its lines too: a claim still PENDING (however
old), a settled one; a declined one frees them (``CreditAllocation.holding``,
no timer). A line split over two refund shares (two charges, or a card and a
gift card) can have one share paid and the other not; the value its rows
carry against its discounted gross is what is left. Shipping is measured the
same way, per VAT rate.

**Which units that value paid for is each request's own count**
(:func:`paid_units`): all the units it asked for, for as long as it holds
everything it claimed. It is never worked out by comparing the line's value
with the price of units: units of one line can differ by a cent, so a
request declined would move the units of the requests after it.

Shipping is split over the rates the way the receipt splits it
(``order.accounting.taxation.order_vat_lines``: value apportionment, largest
remainder), one piece per rate.

:func:`plan_pieces` returns the *pieces* (``credit_allocation.Piece``: one
per goods line or per shipping rate); ``RefundService`` lays them over the
shares a refund is paid in and stores them as the shares' allocation.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from uuid import UUID

from django.utils.translation import gettext_lazy as _

from order.accounting.credit_allocation import Piece
from order.accounting.taxation import ChargeKind, order_vat_lines
from order.checkout.discounts import CENT, discounted_line_gross
from order.exceptions import PaymentError
from order.models import (
    CreditAllocation,
    Order,
    OrderItem,
    OrderWithdrawal,
)
from order.models.refund_attempt import RefundAttempt, RefundAttemptStatus


def held_shipping(order: Order) -> dict[Decimal, Decimal]:
    """VAT rate to the shipping gross the customer has had back, from the
    sources that hold it (``CreditAllocation.holding``): settled or still
    PENDING, never declined. The part that went back as loyalty points
    counts too: it is no room on the receipt, but it is value returned
    (``CreditAllocation.points``)."""
    shipping: dict[Decimal, Decimal] = defaultdict(Decimal)
    for row in CreditAllocation.objects.holding().filter(
        order=order, kind=ChargeKind.SHIPPING
    ):
        shipping[row.rate] += Decimal(row.amount.amount) + row.points
    return dict(shipping)


@dataclass(frozen=True)
class PaidUnits:
    """What one order line has had back through refunds by lines."""

    total: int = 0
    by_statement: Mapping[int | None, int] = field(default_factory=dict)
    """The units by the withdrawal statement each refund was made for
    (``RefundAttempt.withdrawal``; ``None`` for a refund made for none)."""
    settled: Mapping[int | None, int] = field(default_factory=dict)
    """Those of ``by_statement`` that only a refund reported failed can
    take back, whatever becomes of the refunds still PENDING."""
    in_full: bool = False
    """Whether settled refunds alone have paid back the whole line."""
    unassigned: Mapping[int | None, int] = field(default_factory=dict)
    """Units of ``total`` paid by what several requests have left over
    together, by the statement whose refunds left most of each. No request
    paid for them, so they never close a statement; they only keep its money
    from being offered again (:meth:`given`)."""
    held: Decimal = Decimal(0)
    """The value the line has had back, loyalty points included."""
    spare: Decimal = Decimal(0)
    """The part of ``held`` that pays for no whole unit: what requests that
    lost some of their value have left over."""

    def given(self, statement: int | None) -> int:
        """The units the customer has had the money of through refunds made
        for *statement* (``None``: for none), those its left-overs cover
        included."""
        return self.by_statement.get(statement, 0) + self.unassigned.get(
            statement, 0
        )


NO_UNITS = PaidUnits()


@dataclass
class _LineRefund:
    """What one refund request claimed of one order line, and what it holds
    of it now over all its shares."""

    statement: int | None
    asked: int
    claimed: Decimal
    """What it claimed for the line when it was made."""
    carried: Decimal
    """What its units leaned on besides: money left over from earlier
    requests (:attr:`PaidUnits.spare`)."""
    settled: bool
    """Whether none of its shares is still PENDING."""
    held: Decimal = Decimal(0)

    def cost(self, units: int) -> Decimal:
        """The least that pays for *units* of those it asked for."""
        worth = self.claimed + self.carried
        if units >= self.asked:
            return worth
        return (worth * units / self.asked).quantize(CENT, rounding=ROUND_DOWN)

    def units(self, value: Decimal) -> int:
        """How many of the units it asked for *value* pays for."""
        units = self.asked
        while units > 0 and self.cost(units) > value:
            units -= 1
        return units


def _line_refunds(order: Order) -> dict[int, list[_LineRefund]]:
    """Order line pk to the refund requests that hold some of its value,
    oldest first. Only a claim by lines writes a row with a line
    (``RefundService._allocate_lines_claim``), so every such row has a
    request, and each of its rows repeats what the request asked and claimed
    (``CreditAllocation.quantity``, ``line_claimed``, ``line_carried``):
    they are read once per request."""
    rows = list(
        CreditAllocation.objects.holding()
        .filter(order=order, item__isnull=False)
        .exclude(kind=ChargeKind.SHIPPING)
        .select_related("refund_attempt")
        .order_by("refund_attempt__created_at", "refund_attempt_id", "id")
    )
    unsettled = {
        row.refund_attempt.request_id
        for row in rows
        if row.refund_attempt.status != RefundAttemptStatus.SETTLED
    }
    refunds: dict[int, dict[UUID, _LineRefund]] = defaultdict(dict)
    for row in rows:
        attempt = row.refund_attempt
        refund = refunds[row.item_id].setdefault(
            attempt.request_id,
            _LineRefund(
                statement=attempt.withdrawal_id,
                asked=row.quantity,
                claimed=row.line_claimed,
                carried=row.line_carried,
                settled=attempt.request_id not in unsettled,
            ),
        )
        refund.held += Decimal(row.amount.amount) + row.points
    return {pk: list(by.values()) for pk, by in refunds.items()}


def _take(
    spare: dict[int | None, Decimal], statement: int | None, value: Decimal
) -> None:
    """Take *value* out of the left-overs: out of *statement*'s own first,
    then out of the largest."""
    for source in (
        statement,
        *sorted(spare, key=spare.__getitem__, reverse=True),
    ):
        part = min(spare.get(source, Decimal(0)), value)
        if part > 0:
            spare[source] -= part
            value -= part


def _units_by_statement(
    refunds: Sequence[_LineRefund],
) -> tuple[Counter[int | None], dict[int | None, Decimal]]:
    """The units *refunds* (oldest first) of one line have paid for, and the
    value that is left over, both by the statement they were made for.

    A request that holds everything it claimed has paid for the units it
    asked for, whatever became of the others. One that lost part of it (a
    declined share, a reversal) keeps the whole units the rest pays, and
    what it has left over is there for the next one to lean on: that one
    claimed only the difference for the unit left half paid
    (:func:`plan_pieces`), so it pays for that unit while the other half is
    there."""
    paid: Counter[int | None] = Counter()
    spare: dict[int | None, Decimal] = {None: Decimal(0)}
    for refund in refunds:
        lent = min(refund.carried, sum(spare.values(), Decimal(0)))
        units = refund.units(refund.held + lent)
        paid[refund.statement] += units
        left = refund.held - refund.cost(units)
        if left < 0:
            _take(spare, refund.statement, -left)
        else:
            spare[refund.statement] = (
                spare.get(refund.statement, Decimal(0)) + left
            )
    return +paid, spare


def _settled_units(
    refunds: Sequence[_LineRefund],
) -> Counter[int | None]:
    """The units of :func:`_units_by_statement` that no refund still PENDING
    can change. While one is, only what each settled request paid from its
    own money is certain: which request leans on which left-over is known
    once nothing is in flight."""
    if all(refund.settled for refund in refunds):
        return _units_by_statement(refunds)[0]
    paid: Counter[int | None] = Counter()
    for refund in refunds:
        if refund.settled:
            paid[refund.statement] += refund.units(refund.held)
    return +paid


def paid_units(order: Order) -> dict[int, PaidUnits]:
    """Order line pk to the units its refunds have paid for, for each line a
    refund by lines holds some value of (:data:`NO_UNITS` for any other).

    The units are those the refund requests asked for, so one declined or
    reversed gives back its own and no other's
    (:func:`_units_by_statement`). A further unit the line's value covers
    (one that several requests have left over together, or what a line
    refunded to the last cent has left) is counted in the total and in
    ``unassigned``, never as a unit a request paid for: the next share
    declined could turn that round, after a statement was closed on it. One
    worth less than a cent is counted in the total only. A line that has a cent to come always has a unit left
    to refund it with.

    Everything is read in one query: a share can be declined at any moment,
    the order's lock held or not, and units counted before it beside a value
    read after it would price the next refund wrong."""
    lines = _line_refunds(order)
    if not lines:
        return {}
    items = {item.pk: item for item in OrderItem.objects.filter(order=order)}
    gross = discounted_line_gross(order, list(items.values()))
    units = {}
    for pk, refunds in lines.items():
        quantity = items[pk].quantity
        paid, spare = _units_by_statement(refunds)
        held = sum((refund.held for refund in refunds), Decimal(0))
        most = quantity if held >= gross[pk] else quantity - 1
        counted = total = min(sum(paid.values()), most)
        while (
            total < quantity
            and _units_value(gross[pk], quantity, total + 1) <= held
        ):
            total += 1
        unassigned: Counter[int | None] = Counter()
        for unit in range(counted, total):
            value = _units_value(gross[pk], quantity, unit + 1) - _units_value(
                gross[pk], quantity, unit
            )
            if value > 0:
                most_left = max(spare, key=lambda by: (spare[by], by is None))
                unassigned[most_left] += 1
                _take(spare, most_left, value)
        units[pk] = PaidUnits(
            total=total,
            by_statement=paid,
            settled=_settled_units(refunds),
            in_full=gross[pk]
            <= sum(
                (refund.held for refund in refunds if refund.settled),
                Decimal(0),
            ),
            unassigned=unassigned,
            held=held,
            spare=sum(spare.values(), Decimal(0)),
        )
    return units


def statement_refund_room(
    order: Order, withdrawal: OrderWithdrawal
) -> dict[int, int]:
    """Per order line of *withdrawal*, the units of the statement no refund
    made for it has paid for yet. A restock does not count: goods back on
    the shelf are not money back to the customer, and the usual order is
    the goods first, then the refund. A refund still PENDING counts: its
    units are not offered again. (A restock has its own room,
    ``quantity - restocked`` on the statement's line. What marks a statement
    refunded is ``WithdrawalService._covered``.)

    It is never more than the units its order line still has unrefunded:
    no refund can pay back more, and a line refunded in full has paid for
    every statement on it, linked or not.

    A unit its own refunds paid with what they have left over together is
    not offered again either: the customer has that money
    (``PaidUnits.unassigned``). The statement stays accepted for it, and staff
    close it by hand. What the refunds of another statement left over is held
    back from that one only."""
    paid = paid_units(order)
    room = {}
    for line in withdrawal.items.select_related("order_item"):
        units = paid.get(line.order_item_id, NO_UNITS)
        room[line.order_item_id] = min(
            max(line.quantity - units.given(withdrawal.pk), 0),
            line.order_item.quantity - units.total,
        )
    return room


def _units_value(gross: Decimal, quantity: int, units: int) -> Decimal:
    """The value of the first ``units`` of ``quantity`` units worth
    ``gross`` together; the last unit takes the remainder."""
    if units >= quantity:
        return gross
    return (gross * units / quantity).quantize(CENT, rounding=ROUND_HALF_UP)


def _carried(paid: PaidUnits, worth: Decimal) -> Decimal:
    """How much of the next unit the line's refunds have paid already: what
    they hold beyond the *worth* of the units they have paid for. Never more
    than they really have left over, so that a cent of rounding between
    units is not taken for money the next refund leans on."""
    return min(max(paid.held - worth, Decimal(0)), paid.spare)


def plan_pieces(
    order: Order,
    requested: Mapping[int, int],
    *,
    include_shipping: bool,
    lock: bool = False,
    allow_empty: bool = False,
) -> list[Piece]:
    """The pieces of a refund of ``requested`` (order line pk to units) and,
    when asked, the shipping that has not been refunded yet.

    With ``lock`` (a refund being claimed; the caller holds the order lock)
    the lines are locked in pk order; without it the plan is a quote, for a
    dialog to show. A line's piece is the value of the units asked for
    beyond those its refunds have paid for (:func:`paid_units`), less what
    earlier refunds left over towards the next unit, which the piece records
    (``line_carried``): its units are paid for only while that is there.

    Raises :class:`~order.exceptions.PaymentError` for a line that is not
    the order's, more units than the line has left, a shipping with
    nothing left to refund or not charged, or a refund of nothing (not
    with ``allow_empty``: lines worth nothing, returned for the shelf only).
    """
    lines = OrderItem.objects.filter(order=order).order_by("pk")
    if lock:
        lines = lines.select_for_update(of=("self",))
    rows = list(lines)
    by_pk = {item.pk: item for item in rows}
    try:
        gross = discounted_line_gross(order, rows)
        paid_for = paid_units(order)
    except ValueError as exc:
        raise PaymentError(str(exc)) from exc

    pieces: list[Piece] = []
    for pk in sorted(requested):
        units = requested[pk]
        item = by_pk.get(pk)
        if item is None:
            raise PaymentError(_("A line to refund is not on this order."))
        if units < 1:
            raise PaymentError(_("Refund at least one unit of a line."))
        paid = paid_for.get(pk, NO_UNITS)
        done = paid.total
        if done + units > item.quantity:
            raise PaymentError(
                _(
                    "%(name)s: %(requested)s unit(s) cannot be refunded, "
                    "%(sold)s were sold and %(paid)s already paid back."
                )
                % {
                    "name": item.product_name,
                    "requested": units,
                    "sold": item.quantity,
                    "paid": done,
                }
            )
        value = _units_value(gross[pk], item.quantity, done + units) - paid.held
        if value > 0:
            pieces.append(
                Piece(
                    kind=ChargeKind.GOODS,
                    rate=Decimal(item.vat_rate),
                    amount=value,
                    item_pk=pk,
                    quantity=units,
                    line_claimed=value,
                    line_carried=_carried(
                        paid, _units_value(gross[pk], item.quantity, done)
                    ),
                )
            )

    if include_shipping:
        shipping = [
            line
            for line in order_vat_lines(order, rows)
            if line.kind == ChargeKind.SHIPPING
        ]
        if not shipping:
            raise PaymentError(_("This order has no shipping to refund."))
        returned = held_shipping(order)
        left = [
            (line.rate, line.gross - returned.get(line.rate, Decimal(0)))
            for line in shipping
        ]
        left = [(rate, amount) for rate, amount in left if amount > 0]
        if not left:
            raise PaymentError(
                _("The shipping of this order was already refunded.")
            )
        pieces.extend(
            Piece(kind=ChargeKind.SHIPPING, rate=rate, amount=amount)
            for rate, amount in left
        )

    if not pieces and not allow_empty:
        raise PaymentError(
            _(
                "The lines chosen are worth nothing, so there is nothing to "
                "refund."
            )
        )
    return pieces


@dataclass(frozen=True)
class LineRequest:
    """What a refund by lines asked for: units per order line pk and
    whether the shipping was part of it."""

    units: Mapping[int, int]
    include_shipping: bool


def request_of(rows: Iterable[CreditAllocation]) -> LineRequest:
    """The request the rows of one refund (all its shares) were made for."""
    units: dict[int, int] = {}
    shipping = False
    for row in rows:
        if row.kind == ChargeKind.SHIPPING:
            shipping = True
        elif row.item_id is not None:
            units[row.item_id] = max(units.get(row.item_id, 0), row.quantity)
    return LineRequest(units=units, include_shipping=shipping)


@dataclass(frozen=True)
class PendingRequest:
    """A refund by lines whose provider call has an unknown outcome."""

    request_id: UUID
    request: LineRequest
    amount: Decimal
    shares: tuple[RefundAttempt, ...]


def request_groups(order: Order) -> dict[UUID, list[RefundAttempt]]:
    """Every refund-by-lines request of the order (all statuses), by its
    ``request_id``, shares oldest first."""
    groups: dict[UUID, list[RefundAttempt]] = defaultdict(list)
    for attempt in RefundAttempt.objects.filter(order=order).order_by(
        "created_at", "id"
    ):
        if attempt.request_id is not None:
            groups[attempt.request_id].append(attempt)
    return groups


def pending_request(order: Order) -> PendingRequest | None:
    """The newest refund by lines that still has a live PENDING share (a
    provider call whose outcome is unknown), for the dialog to offer a
    retry of it under the same idempotency keys."""
    live_ids = set(
        RefundAttempt.objects.live()
        .filter(order=order, request_id__isnull=False)
        .values_list("request_id", flat=True)
    )
    best: PendingRequest | None = None
    for request_id, shares in request_groups(order).items():
        if request_id not in live_ids:
            continue
        rows = CreditAllocation.objects.filter(refund_attempt__in=shares)
        best = PendingRequest(
            request_id=request_id,
            request=request_of(rows),
            amount=sum(
                (
                    Decimal(share.amount.amount)
                    for share in shares
                    if share.status != RefundAttemptStatus.DECLINED
                ),
                Decimal(0),
            ),
            shares=tuple(shares),
        )
    return best
