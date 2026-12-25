"""Which promotion holds each cart line, and what each takes off it.

Pure: no ORM, no cart, no currency. ``promotion.engine.stacking`` turns the
promotions a cart earns into :class:`LineClaim` and reads the shares back.
The rule, and the carts it was written from, are in ``docs/promotions.md``:

* a line is held by one promotion that does not combine, or by every
  combining one that covers it together, whichever way the shopper pays
  least;
* no line gets less than its best line-level discount: a claim with no
  limit, or the combining ones with none together. A product page shows only
  such discounts, so it never shows less than a cart charges;
* a claim with a limit is an amount given once. What it gives goes first to
  what its lines gave up for it, then to them by what it covers of each;
* an amount off the whole order never stands beside another order-wide
  discount one of the two does not combine with: the lines it covers are its
  own, but for those a promotion on products holds.

Splitting amounts over lines for the lowest total is a knapsack problem. The
search here improves the split one line at a time from a few starts, so it is
bounded: nearly always the lowest total there is, never a line below what its
page shows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from order.checkout.discounts import CENT, allocate_capped

ZERO = Decimal(0)

#: The holder of a line the combining claims share.
TOGETHER = -1

type Shares = dict[int, Decimal]


@dataclass(frozen=True, slots=True)
class LineClaim:
    """What a promotion would take off the lines it covers.

    ``wants`` is per line, to the cent and never above the line's value.
    ``limit`` is the most it takes off all of them together, or ``None``.
    """

    wants: Mapping[int, Decimal]
    limit: Decimal | None
    combines: bool
    whole_order: bool

    @property
    def worth(self) -> Decimal:
        """What it takes off when it holds every line it covers."""
        total = sum(self.wants.values(), ZERO)
        return total if self.limit is None else min(total, self.limit)


@dataclass(frozen=True, slots=True)
class _Settled:
    total: Decimal
    shares: list[Shares]


def settle_lines(
    values: Mapping[int, Decimal], claims: Sequence[LineClaim]
) -> list[Shares]:
    """The share of every line each of ``claims`` takes, in their order.

    ``values`` is what each line costs before any of them. Of two that are
    worth the same to the shopper the earlier claim holds the line, and one
    that does not combine before the combining ones.
    """
    return _Split(values, claims).best().shares


class _Split:
    def __init__(
        self, values: Mapping[int, Decimal], claims: Sequence[LineClaim]
    ) -> None:
        self.values = values
        # A limit this cart does not reach is none.
        self.claims = [
            claim
            if claim.limit is None
            or claim.limit < sum(claim.wants.values(), ZERO)
            else LineClaim(claim.wants, None, claim.combines, claim.whole_order)
            for claim in claims
        ]
        self.amounts = [
            index
            for index, claim in enumerate(self.claims)
            if claim.limit is not None and not claim.combines
        ]
        self.shared = [
            index for index, claim in enumerate(self.claims) if claim.combines
        ]
        self.floor: dict[int, Decimal] = {}
        #: Line -> its best line-level holder.
        self.own: dict[int, int] = {}
        #: Line -> who may keep it out of an order-wide amount, besides an
        #: amount on products.
        self.on_products: dict[int, list[int]] = {}
        for line, value in values.items():
            self._read(line, value)

    def _read(self, line: int, value: Decimal) -> None:
        def best(*, on_products: bool) -> int | None:
            holders = [
                index
                for index, claim in enumerate(self.claims)
                if not claim.combines
                and claim.limit is None
                and claim.wants.get(line)
                and not (on_products and claim.whole_order)
            ]
            return max(
                holders,
                key=lambda index: self.claims[index].wants[line],
                default=None,
            )

        together = [
            self.claims[index]
            for index in self.shared
            if self.claims[index].wants.get(line)
        ]
        combined = min(
            value,
            sum(
                (
                    claim.wants[line]
                    for claim in together
                    if claim.limit is None
                ),
                ZERO,
            ),
        )
        alone = best(on_products=False)
        alone_worth = (
            self.claims[alone].wants[line] if alone is not None else ZERO
        )
        self.floor[line] = max(alone_worth, combined)
        self.own[line] = (
            alone if alone is not None and alone_worth >= combined else TOGETHER
        )
        holder = best(on_products=True)
        if holder is not None:
            self.on_products[line] = [holder]
        if together and not any(claim.whole_order for claim in together):
            self.on_products.setdefault(line, []).append(TOGETHER)

    def best(self) -> _Settled:
        if all(claim.limit is None for claim in self.claims):
            # Every line has its floor from its own holder.
            settled = self._settled(self.own, None)
            assert settled is not None
            return settled
        found = [self._search(None)]
        # An order-wide amount is used by itself or not at all.
        found += [
            self._search(index)
            for index in self.amounts
            if self.claims[index].whole_order
        ]
        if any(self._is_order_amount(index) for index in self.shared):
            found.append(self._search(TOGETHER))
        # ``max`` keeps the first of equals: the fewest promotions spent.
        return max(
            (settled for settled in found if settled is not None),
            key=lambda settled: settled.total,
        )

    def _is_order_amount(self, index: int) -> bool:
        claim = self.claims[index]
        return claim.limit is not None and claim.whole_order

    def _takes(self, taker: int | None, line: int) -> bool:
        """Whether the order-wide amount in use covers the line, and could
        give it its floor: one that cannot leaves it what it has."""
        if taker is None:
            return False
        if taker != TOGETHER:
            return self.claims[taker].wants.get(line, ZERO) >= max(
                self.floor[line], CENT
            )
        covering = [
            index for index in self.shared if self.claims[index].wants.get(line)
        ]
        return any(self._is_order_amount(index) for index in covering) and (
            sum((self.claims[index].wants[line] for index in covering), ZERO)
            >= self.floor[line]
        )

    def _holders(self, taker: int | None, line: int) -> list[int]:
        """Who may hold the line while *taker* is the order-wide amount."""
        if self._takes(taker, line):
            assert taker is not None
            holders = [taker]
            holders += [
                holder
                for holder in self.on_products.get(line, [])
                if holder != taker
            ]
        else:
            holders = [self.own[line]]
            if TOGETHER not in holders:
                holders.append(TOGETHER)
        holders += [
            index
            for index in self.amounts
            if not self.claims[index].whole_order
            and self.claims[index].wants.get(line)
        ]
        return holders

    def _search(self, taker: int | None) -> _Settled | None:
        """The best split found with *taker* as the one order-wide amount."""
        choices = {line: self._holders(taker, line) for line in self.values}
        starts = [
            {
                line: self.on_products[line][0]
                if self._takes(taker, line) and line in self.on_products
                else holders[0]
                for line, holders in choices.items()
            }
        ]
        for wanted in {holder for row in choices.values() for holder in row}:
            starts.append(
                {
                    line: wanted if wanted in holders else starts[0][line]
                    for line, holders in choices.items()
                }
            )
        contested = sorted(
            (line for line, holders in choices.items() if len(holders) > 1),
            key=lambda line: (self.floor[line], -self.values[line], line),
        )
        best: _Settled | None = None
        for start in starts:
            settled = self._improved(start, choices, contested, taker)
            if settled is not None and (
                best is None or settled.total > best.total
            ):
                best = settled
        return best

    def _improved(
        self,
        holder: dict[int, int],
        choices: Mapping[int, list[int]],
        contested: Sequence[int],
        taker: int | None,
    ) -> _Settled | None:
        """*holder* with lines moved one at a time while the total falls."""
        settled = self._settled(holder, taker)
        moved = True
        while moved:
            moved = False
            for line in contested:
                for other in choices[line]:
                    if other == holder[line]:
                        continue
                    candidate = {**holder, line: other}
                    result = self._settled(candidate, taker)
                    if result is not None and (
                        settled is None or result.total > settled.total
                    ):
                        holder, settled, moved = candidate, result, True
        return settled

    def _settled(
        self, holder: Mapping[int, int], taker: int | None
    ) -> _Settled | None:
        """The shares when each line is held so, or ``None`` when a line
        would get less than its floor."""
        shares: list[Shares] = [{} for _claim in self.claims]
        members: dict[int, list[int]] = {}
        for line, index in holder.items():
            members.setdefault(index, []).append(line)
        for index, lines in members.items():
            if index == TOGETHER:
                if not self._share_together(lines, taker, shares):
                    return None
                continue
            claim = self.claims[index]
            if claim.limit is None:
                shares[index] = {line: claim.wants[line] for line in lines}
                if any(
                    shares[index][line] < self.floor[line] for line in lines
                ):
                    return None
                continue
            needs = {line: self.floor[line] for line in lines}
            room = {line: claim.wants[line] for line in lines}
            if (
                any(needs[line] > room[line] for line in lines)
                or sum(needs.values(), ZERO) > claim.limit
            ):
                return None
            shares[index] = _add(
                needs,
                _spread(
                    claim.limit - sum(needs.values(), ZERO), claim, room, needs
                ),
            )
        return _Settled(
            sum((amount for row in shares for amount in row.values()), ZERO),
            shares,
        )

    def _share_together(
        self, lines: Iterable[int], taker: int | None, shares: list[Shares]
    ) -> bool:
        """Take the combining claims off *lines*: first the ones without a
        limit, then the amounts, each in order. Whether every line got its
        floor."""
        left = {line: self.values[line] for line in lines}
        used = [
            index
            for index in self.shared
            if taker == TOGETHER or not self._is_order_amount(index)
        ]
        for index in used:
            claim = self.claims[index]
            if claim.limit is None:
                shares[index] = {
                    line: min(claim.wants[line], left[line])
                    for line in left
                    if claim.wants.get(line)
                }
                for line, amount in shares[index].items():
                    left[line] -= amount
        amounts = [
            index for index in used if self.claims[index].limit is not None
        ]
        given: dict[int, Shares] = {
            index: {
                line: ZERO
                for line in left
                if self.claims[index].wants.get(line)
            }
            for index in amounts
        }
        # What a line still lacks of its floor comes first. Every amount then
        # gives the rest by what it covers of each.
        lacks = {
            line: max(ZERO, self.floor[line] - (self.values[line] - left[line]))
            for line in left
        }
        lacked = dict(lacks)
        self._give(given, lacks)
        for line, amount in lacks.items():
            left[line] -= lacked[line] - amount
        self._give(given, left)
        for index in amounts:
            shares[index] = given[index]
        return all(
            self.values[line] - left[line] >= self.floor[line] for line in left
        )

    def _give(
        self, given: Mapping[int, Shares], room: dict[int, Decimal]
    ) -> None:
        """Put on the lines all the amounts of *given* can within *room*,
        each in turn. What one cannot place goes where another gave, which
        gives as much elsewhere; no line loses any of what it has."""
        for index, had in given.items():
            claim = self.claims[index]
            more = _spread(
                self._rest(given, index),
                claim,
                {
                    line: min(claim.wants[line], room[line] + had[line])
                    for line in had
                },
                had,
            )
            for line, amount in more.items():
                had[line] += amount
                room[line] -= amount
        for index in given:
            while self._rest(given, index) > 0 and self._pass_on(
                index, given, room
            ):
                pass

    def _rest(self, given: Mapping[int, Shares], index: int) -> Decimal:
        limit = self.claims[index].limit
        assert limit is not None
        return limit - sum(given[index].values(), ZERO)

    def _pass_on(
        self,
        giver: int,
        given: Mapping[int, Shares],
        room: dict[int, Decimal],
    ) -> bool:
        """Let *giver* give more through the fewest others: it takes over what
        one of them gave a line, which gives that to a next line, up to one
        with *room*. Whether there was such a way."""
        #: Amount -> (who takes over from it, on which line).
        came: dict[int, tuple[int, int] | None] = {giver: None}
        queue = [giver]
        for index in queue:
            for line, amount in given[index].items():
                spare = self.claims[index].wants[line] - amount
                if spare <= 0:
                    continue
                if room[line] <= 0:
                    for other in given:
                        if other not in came and given[other].get(line, ZERO):
                            came[other] = (index, line)
                            queue.append(other)
                    continue
                steps = []
                at = index
                moved = min(spare, room[line], self._rest(given, giver))
                while (step := came[at]) is not None:
                    taker, over = step
                    moved = min(
                        moved,
                        given[at][over],
                        self.claims[taker].wants[over] - given[taker][over],
                    )
                    steps.append((at, taker, over))
                    at = taker
                room[line] -= moved
                given[index][line] += moved
                for loser, taker, over in steps:
                    given[loser][over] -= moved
                    given[taker][over] += moved
                return True
        return False


def _spread(
    amount: Decimal,
    claim: LineClaim,
    room: Mapping[int, Decimal],
    given: Mapping[int, Decimal],
) -> Shares:
    """Split *amount* over the lines of *room* by what *claim* wants of
    each, none past its room less what it was already *given*."""
    return allocate_capped(
        amount,
        {line: claim.wants[line] for line in room},
        {line: room[line] - given[line] for line in room},
    )


def _add(one: Mapping[int, Decimal], other: Mapping[int, Decimal]) -> Shares:
    return {line: one[line] + other[line] for line in one}
