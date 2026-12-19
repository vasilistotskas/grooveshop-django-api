"""How long a store's customers may withdraw from a distance sale.

Art. 9 of Directive 2011/83/EU gives 14 days; a
store can lengthen it with its return window (``RETURN_WINDOW_DAYS``) and
never shorten it. The one rule, read by both places that state a period:
the order, which records it when it is placed
(``Order.snapshot_placement_terms``), and ``GET /settings/public``, which
tells the storefront what to state before the order is placed.
"""

from __future__ import annotations

#: The period the Directive gives, the floor of every store's period.
#: ``Order.withdrawal_period_days`` is declared and constrained against it.
LEGAL_WITHDRAWAL_DAYS = 14


def withdrawal_period_days(return_window_days: int) -> int:
    """The withdrawal period of a store whose return window is
    *return_window_days* (``0`` when it states none)."""
    return max(LEGAL_WITHDRAWAL_DAYS, return_window_days)
