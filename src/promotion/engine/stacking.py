"""The promotions a cart earns, weighed against each other line by line."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from djmoney.money import Money

from promotion.engine.lines import settle_lines
from promotion.engine.results import (
    AppliedPromotion,
    CartDiscountResult,
    EarnedPromotion,
)
from promotion.enum import CouponRejectionReason


def settle(
    earned: Sequence[EarnedPromotion],
    cart_items,
    currency: str,
    result: CartDiscountResult,
) -> list[AppliedPromotion]:
    """The promotions that hold a line, with what each takes off which.

    On each line a promotion that does not combine competes with the others
    and with the combining ones together (``engine.lines``). A code is used
    only when the cart costs less with it: one that holds no line, or that
    the cart is no cheaper with, is refused in ``result``.
    """
    ordered = sorted(earned, key=_rank)
    applied = _applied(ordered, cart_items, currency)
    codes = [entry for entry in ordered if entry.code is not None]
    if codes:
        without = _applied(
            [entry for entry in ordered if entry.code is None],
            cart_items,
            currency,
        )
        if _total(applied) <= _total(without):
            applied = without
        used = {entry.code.pk for entry in applied if entry.code is not None}
        result.rejected.extend(
            (entry.code.code, str(CouponRejectionReason.COMBINATION_DISALLOWED))
            for entry in codes
            if entry.code is not None and entry.code.pk not in used
        )
    return applied


def _rank(entry: EarnedPromotion) -> tuple[bool, bool, int, int]:
    """The combining ones apply in the order of their priority. Of two that
    do not combine and are worth the same, the one without a code holds the
    line, then the lower priority number."""
    promotion = entry.promotion
    return (
        not promotion.stackable,
        entry.code is not None and not promotion.stackable,
        promotion.priority,
        promotion.pk,
    )


def _total(applied: Sequence[AppliedPromotion]) -> Decimal:
    return sum((entry.amount.amount for entry in applied), Decimal(0))


def _applied(
    earned: Sequence[EarnedPromotion], cart_items, currency: str
) -> list[AppliedPromotion]:
    shares = settle_lines(
        {item.pk: Decimal(item.total_price.amount) for item in cart_items},
        [entry.claim for entry in earned],
    )
    applied = []
    for entry, taken in zip(earned, shares, strict=True):
        lines = {pk: amount for pk, amount in taken.items() if amount > 0}
        if lines:
            applied.append(
                AppliedPromotion(
                    entry.promotion,
                    entry.code,
                    Money(sum(lines.values(), Decimal(0)), currency),
                    lines,
                )
            )
    return applied
