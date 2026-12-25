"""``promotion.engine.lines`` over random carts, against the rule of
``docs/promotions.md`` and a reference that tries every way to hold them.

No database. The reference (:class:`Reference`) is written from the rule, in
whole cents, and shares no code with the engine.
"""

from __future__ import annotations

import random
from decimal import ROUND_HALF_UP, Decimal
from itertools import product
from typing import NamedTuple

import pytest

from promotion.engine.lines import LineClaim, settle_lines

CENT = Decimal("0.01")
SHARED = "shared"

CARTS_PER_SEED = 1500


class Cart(NamedTuple):
    values: dict[int, Decimal]
    claims: list[LineClaim]


def _percent(unit: Decimal, percent: int) -> Decimal:
    return min(
        unit, (unit * percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    )


def _cart(rng: random.Random) -> Cart:
    lines = range(1, rng.randint(1, 4) + 1)
    unit = {
        line: Decimal(rng.choice([rng.randint(1, 300), rng.randint(100, 5000)]))
        / 100
        for line in lines
    }
    pieces = {line: rng.choice([1, 1, 2, 3]) for line in lines}
    values = {line: unit[line] * pieces[line] for line in lines}
    claims = []
    for _ in range(rng.randint(1, 4)):
        whole = rng.random() < 0.45
        covered = [
            line for line in lines if rng.random() < (0.9 if whole else 0.5)
        ] or [1]
        kind = rng.choice(["percent", "percent", "ceiling", "amount", "units"])
        limit = None
        if kind in {"percent", "ceiling"}:
            percent = rng.choice([5, 10, 15, 20, 25, 30, 50, 100])
            wants = {
                line: pieces[line] * _percent(unit[line], percent)
                for line in covered
            }
            if kind == "ceiling":
                limit = Decimal(rng.randint(1, 2000)) / 100
        elif kind == "amount":
            wants = {line: values[line] for line in covered}
            limit = Decimal(rng.randint(50, 3000)) / 100
        else:
            whole = False
            wants = {
                line: unit[line] * rng.randint(1, pieces[line])
                for line in covered
            }
        claims.append(
            LineClaim(
                {line: amount for line, amount in wants.items() if amount},
                limit,
                combines=rng.random() < 0.4,
                whole_order=whole,
            )
        )
    return Cart(values, claims)


def _cents(amount: Decimal) -> int:
    return int(amount * 100)


class Reference:
    """The most a cart can take off, trying every holder of every line."""

    def __init__(self, cart: Cart) -> None:
        self.values = {line: _cents(v) for line, v in cart.values.items()}
        self.wants = [
            {line: _cents(amount) for line, amount in claim.wants.items()}
            for claim in cart.claims
        ]
        self.limits = [
            None
            if claim.limit is None or _cents(claim.limit) >= sum(wants.values())
            else _cents(claim.limit)
            for claim, wants in zip(cart.claims, self.wants, strict=True)
        ]
        self.claims = cart.claims
        self.shared = [i for i, c in enumerate(cart.claims) if c.combines]
        self.alone = [i for i, c in enumerate(cart.claims) if not c.combines]
        self.together = {
            line: min(
                value,
                sum(
                    self.wants[i].get(line, 0)
                    for i in self.shared
                    if self.limits[i] is None
                ),
            )
            for line, value in self.values.items()
        }
        #: Rule 2.
        self.floor = {
            line: max(
                [self.together[line]]
                + [
                    self.wants[i].get(line, 0)
                    for i in self.alone
                    if self.limits[i] is None
                ]
            )
            for line in self.values
        }

    def _order_amount(self, i: int) -> bool:
        return self.limits[i] is not None and self.claims[i].whole_order

    def _belongs_to(self, used: int | str | None, line: int) -> bool:
        """Rule 5: the order-wide amount in use covers the line, and can
        give it as much as it has without it."""
        if used is None:
            return False
        if used != SHARED:
            assert isinstance(used, int)
            return self.wants[used].get(line, 0) >= max(1, self.floor[line])
        covering = [i for i in self.shared if line in self.wants[i]]
        return any(self._order_amount(i) for i in covering) and (
            sum(self.wants[i][line] for i in covering) >= self.floor[line]
        )

    def _may_hold(self, holder: int | str, used, line: int) -> bool:
        if holder != SHARED:
            assert isinstance(holder, int)
            if line not in self.wants[holder]:
                return False
            if holder == used:
                return True
            if self._order_amount(holder):
                return False
            return not (
                self._belongs_to(used, line) and self.claims[holder].whole_order
            )
        if used == SHARED or not self._belongs_to(used, line):
            return True
        return not any(
            self.claims[i].whole_order and line in self.wants[i]
            for i in self.shared
        )

    def _once(self, holders: dict, used) -> int | None:
        """What the lines take off when held so, or None when one of them
        would get less than its floor."""
        total = 0
        for i in self.alone:
            lines = [line for line, holder in holders.items() if holder == i]
            wants = sum(self.wants[i][line] for line in lines)
            limit = self.limits[i]
            if any(self.wants[i][line] < self.floor[line] for line in lines):
                return None
            if limit is not None and limit < sum(
                self.floor[line] for line in lines
            ):
                return None
            total += wants if limit is None else min(wants, limit)
        lines = [line for line, holder in holders.items() if holder == SHARED]
        total += sum(self.together[line] for line in lines)
        amounts = [
            i
            for i in self.shared
            if self.limits[i] is not None
            and (used == SHARED or not self._order_amount(i))
        ]
        lacks = {line: self.floor[line] - self.together[line] for line in lines}
        if self._flow(amounts, lacks) < sum(lacks.values()):
            return None
        return total + self._flow(
            amounts,
            {line: self.values[line] - self.together[line] for line in lines},
        )

    def _flow(self, amounts: list[int], room: dict[int, int]) -> int:
        """The most *amounts* can put on the lines, each within its limit,
        what it wants of a line, and the room of the line: a minimum cut."""
        cuts = []
        for kept in product([True, False], repeat=len(amounts)):
            chosen = [i for i, keep in zip(amounts, kept, strict=True) if keep]
            cut = sum(
                self.limits[i] or 0
                for i, keep in zip(amounts, kept, strict=True)
                if not keep
            )
            cut += sum(
                min(space, sum(self.wants[i].get(line, 0) for i in chosen))
                for line, space in room.items()
            )
            cuts.append(cut)
        return min(cuts)

    def best(self) -> int:
        most = 0
        for used in [
            None,
            SHARED,
            *(i for i in self.alone if self._order_amount(i)),
        ]:
            choices = [
                [
                    holder
                    for holder in [SHARED, *self.alone]
                    if self._may_hold(holder, used, line)
                ]
                for line in self.values
            ]
            for chosen in product(*choices):
                total = self._once(
                    dict(zip(self.values, chosen, strict=True)), used
                )
                most = max(most, total or 0)
        return most


def _off(shares: list[dict[int, Decimal]], line: int) -> Decimal:
    return sum((row.get(line, Decimal(0)) for row in shares), Decimal(0))


@pytest.mark.parametrize("seed", range(4))
def test_random_carts_follow_the_rule(seed):
    rng = random.Random(seed)
    lowest = 0
    for _ in range(CARTS_PER_SEED):
        cart = _cart(rng)
        reference = Reference(cart)

        shares = settle_lines(cart.values, cart.claims)

        for line, value in cart.values.items():
            off = _off(shares, line)
            # Never below what the page shows, never below zero.
            assert _cents(off) >= reference.floor[line], cart
            assert off <= value, cart
            held_by = [
                claim
                for claim, row in zip(cart.claims, shares, strict=True)
                if row.get(line)
            ]
            assert len(held_by) <= 1 or all(c.combines for c in held_by), cart
        for claim, row in zip(cart.claims, shares, strict=True):
            assert all(
                0 <= amount <= claim.wants[line]
                and amount == amount.quantize(CENT)
                for line, amount in row.items()
            ), cart
            if claim.limit is not None:
                assert sum(row.values()) <= claim.limit, cart
        total = _cents(sum(_off(shares, line) for line in cart.values))
        most = reference.best()
        assert total <= most, cart
        lowest += total == most
    # The split of amounts is a bounded search: nearly always the best.
    assert lowest / CARTS_PER_SEED >= 0.995


@pytest.mark.parametrize("seed", range(4))
def test_without_amounts_every_line_has_exactly_its_best(seed):
    rng = random.Random(100 + seed)
    for _ in range(CARTS_PER_SEED):
        cart = _cart(rng)
        cart = Cart(
            cart.values,
            [
                LineClaim(c.wants, None, c.combines, c.whole_order)
                for c in cart.claims
            ],
        )
        floor = Reference(cart).floor

        shares = settle_lines(cart.values, cart.claims)

        assert {
            line: _cents(_off(shares, line)) for line in cart.values
        } == floor, cart


def test_the_order_of_the_lines_changes_no_total():
    rng = random.Random(7)
    for _ in range(300):
        cart = _cart(rng)
        backwards = dict(reversed(cart.values.items()))

        assert sum(
            _off(settle_lines(cart.values, cart.claims), line)
            for line in cart.values
        ) == sum(
            _off(settle_lines(backwards, cart.claims), line)
            for line in cart.values
        )


def _amount(limit: int, *lines: int) -> LineClaim:
    return LineClaim(
        dict.fromkeys(lines, Decimal("12.40")),
        Decimal(limit),
        combines=True,
        whole_order=False,
    )


@pytest.mark.parametrize(
    ("claims", "shares"),
    [
        (
            [_amount(10, 1, 2), _amount(10, 1)],
            [{1: "2.40", 2: "7.60"}, {1: "10.00"}],
        ),
        (
            [_amount(10, 1), _amount(10, 1, 2)],
            [{1: "10.00"}, {1: "2.40", 2: "7.60"}],
        ),
        # The last one has only line 1 to go to: the second leaves it for
        # line 2, and the first line 2 for line 3.
        (
            [_amount(12, 2, 3), _amount(12, 1, 2), _amount(12, 1)],
            [
                {2: "0.80", 3: "11.20"},
                {1: "0.40", 2: "11.60"},
                {1: "12.00"},
            ],
        ),
    ],
    ids=["shared-first", "shared-last", "two-steps"],
)
def test_combining_amounts_give_all_they_can_in_any_order(claims, shares):
    values = dict.fromkeys((1, 2, 3), Decimal("12.40"))

    assert settle_lines(values, claims) == [
        {line: Decimal(amount) for line, amount in row.items()}
        for row in shares
    ]
