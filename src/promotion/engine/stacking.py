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
    without = _applied(
        [entry for entry in earned if entry.code is None], cart_items, currency
    )
    if all(entry.code is None for entry in earned):
        return without
    return settle_codes(earned, without, cart_items, currency, result)


def settle_codes(
    earned: Sequence[EarnedPromotion],
    without: list[AppliedPromotion],
    cart_items,
    currency: str,
    result: CartDiscountResult,
) -> list[AppliedPromotion]:
    """``settle`` for a cart with codes whose promotions *without* any of
    them are settled already: the coupon picker weighs every code against
    the one cart."""
    applied = _applied(earned, cart_items, currency)
    if _total(applied) <= _total(without):
        applied = without
    used = {entry.code.pk for entry in applied if entry.code is not None}
    result.rejected.extend(
        (entry.code.code, str(CouponRejectionReason.COMBINATION_DISALLOWED))
        for entry in sorted(earned, key=_rank)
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
    ordered = sorted(earned, key=_rank)
    shares = settle_lines(
        {item.pk: Decimal(item.total_price.amount) for item in cart_items},
        [entry.claim for entry in ordered],
    )
    applied = []
    for entry, taken in zip(ordered, shares, strict=True):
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
