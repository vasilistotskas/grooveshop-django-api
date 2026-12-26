"""The validators of a store setting that is a plain number, at a permanent
address.

``src/settings/store_settings.py`` names each store setting's validator by a
dotted path, and ``tenant.settings_metadata.sync_setting_metadata`` writes
that path into every store's ``extra_settings.Setting`` row on each
``migrate``. This module is the address the data uses: it never moves, and a
function added here is named by a declaration one release later
(``docs/store-features.md``).
"""

from __future__ import annotations

import math
from decimal import Decimal


def _is_whole(value: object, *, lowest: int) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= lowest
    )


def _is_amount(value: object) -> bool:
    return (
        isinstance(value, int | float | Decimal)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def validate_whole_from_zero_setting(value: object) -> bool:
    """A whole number where 0 means something: off, no limit, for ever."""
    return _is_whole(value, lowest=0)


def validate_whole_from_one_setting(value: object) -> bool:
    """A whole number where 0 would do harm: a period of 0 days deletes every
    cart, a limit of 0 results finds nothing."""
    return _is_whole(value, lowest=1)


def validate_amount_from_zero_setting(value: object) -> bool:
    """An amount or a rate, 0 included."""
    return _is_amount(value) and Decimal(str(value)) >= 0


def validate_amount_above_zero_setting(value: object) -> bool:
    """An amount that has to be something."""
    return _is_amount(value) and Decimal(str(value)) > 0
