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

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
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
    OrderWithdrawalItem,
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
    held: Decimal = Decimal(0)
    """The value the line has had back, loyalty points included."""
    spare: Decimal = Decimal(0)
    """The part of ``held`` that pays for no whole unit: what requests that
    lost some of their value have left over."""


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
    held: Decimal = Decimal(0)

    def cost(self, units: int) -> Decimal:
        """The least that pays for *units* of those it asked for."""
        worth = self.claimed + self.carried
        if units >= self.asked:
            return worth
        return (worth * units / self.asked).quantize(CENT, rounding=ROUND_DOWN)


def _line_refunds(
    order: Order, *, settled_only: bool
) -> dict[int, list[_LineRefund]]:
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
        if settled_only and attempt.request_id in unsettled:
            continue
        refund = refunds[row.item_id].setdefault(
            attempt.request_id,
            _LineRefund(
                statement=attempt.withdrawal_id,
                asked=row.quantity,
                claimed=row.line_claimed,
                carried=row.line_carried,
            ),
        )
        refund.held += Decimal(row.amount.amount) + row.points
    return {pk: list(by.values()) for pk, by in refunds.items()}


def _lend(
    spare: dict[int | None, Decimal], wanted: Decimal, price: Decimal
) -> None:
    """Take *wanted* out of what the statements have left over: first what
    pays for no whole unit (of *price*) of its own statement."""
    for whole_units_too in (False, True):
        for statement, left in spare.items():
            taken = min(wanted, left if whole_units_too else left % price)
            spare[statement] -= taken
            wanted -= taken


def _units_by_statement(
    refunds: Sequence[_LineRefund], price: Decimal
) -> tuple[dict[int | None, int], Decimal, list[int | None]]:
    """The units *refunds* (oldest first) of one line have paid for, by the
    statement they were made for, and the value that is left over. *price* is
    the most a unit of the line is worth.

    A request that holds everything it claimed has paid for the units it
    asked for, whatever became of the others. One that lost part of it (a
    declined share, a reversal) keeps the whole units the rest pays, and
    what it has left over is there for the next one to lean on: that one
    claimed only the difference for the unit left half paid
    (:func:`plan_pieces`), so it pays for that unit while the other half is
    there. What several requests for one statement have left over together
    pays for units of that statement.

    The third part is the statement of every unit asked for and not paid, in
    the order the units were asked for, so a refund made later never takes
    the place of an earlier one."""
    short: list[int | None] = []
    paid: dict[int | None, int] = defaultdict(int)
    spare: dict[int | None, Decimal] = defaultdict(Decimal)
    for refund in refunds:
        has = refund.held + min(refund.carried, sum(spare.values(), Decimal(0)))
        units = refund.asked
        while units > 0 and refund.cost(units) > has:
            units -= 1
        paid[refund.statement] += units
        short.extend([refund.statement] * (refund.asked - units))
        over = refund.held - refund.cost(units)
        if over < 0:
            _lend(spare, -over, price)
        else:
            spare[refund.statement] += over
    for statement, left in spare.items():
        for _unit in range(int(left // price)):
            paid[statement] += 1
            if statement in short:
                short.remove(statement)
        spare[statement] = left % price
    return paid, sum(spare.values(), Decimal(0)), short


def paid_units(
    order: Order, *, settled_only: bool = False
) -> dict[int, PaidUnits]:
    """Order line pk to the units its refunds have paid for, for each line a
    refund by lines holds some value of (:data:`NO_UNITS` for any other).

    The units are those the refund requests asked for, so one declined or
    reversed gives back its own and no other's
    (:func:`_units_by_statement`). A further unit the line's value covers is
    paid for too: what requests for different statements have left over
    together buys it for the one that is short of it, or both would be paid
    the whole unit again. When none is, it is no statement's: a unit worth
    less than a cent, or what a line refunded to the last cent has left. A
    line that has a cent to come always has a unit left to refund it with.

    Everything is read in one query: a share can be declined at any moment,
    the order's lock held or not, and units counted before it beside a value
    read after it would price the next refund wrong.

    With ``settled_only`` only a request whose every share has settled
    counts: what has actually been paid, never a refund still PENDING, in
    whole or in part."""
    lines = _line_refunds(order, settled_only=settled_only)
    if not lines:
        return {}
    items = {item.pk: item for item in OrderItem.objects.filter(order=order)}
    gross = discounted_line_gross(order, list(items.values()))
    units = {}
    for pk, refunds in lines.items():
        quantity = items[pk].quantity
        price = (gross[pk] / quantity).quantize(CENT, rounding=ROUND_UP)
        paid, spare, short = _units_by_statement(refunds, max(price, CENT))
        held = sum((refund.held for refund in refunds), Decimal(0))
        most = quantity if held >= gross[pk] else quantity - 1
        counted = total = min(sum(paid.values()), most)
        while (
            total < quantity
            and _units_value(gross[pk], quantity, total + 1) <= held
        ):
            total += 1
            if short:
                paid[short.pop(0)] += 1
        further = _units_value(gross[pk], quantity, total) - _units_value(
            gross[pk], quantity, counted
        )
        units[pk] = PaidUnits(
            total=total,
            by_statement={
                statement: count for statement, count in paid.items() if count
            },
            held=held,
            spare=max(spare - further, Decimal(0)),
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
    every statement on it, linked or not."""
    paid = paid_units(order)
    room = {}
    for line in OrderWithdrawalItem.objects.filter(
        withdrawal=withdrawal
    ).select_related("order_item"):
        units = paid.get(line.order_item_id, NO_UNITS)
        line_left = line.order_item.quantity - units.total
        statement_left = line.quantity - min(
            line.quantity, units.by_statement.get(withdrawal.pk, 0)
        )
        room[line.order_item_id] = min(statement_left, line_left)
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
