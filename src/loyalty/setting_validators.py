"""The validators of ``loyalty``'s store settings, at a permanent address.

``src/settings/store_settings.py`` names each store setting's validator by a
dotted path, and ``tenant.settings_metadata.sync_setting_metadata`` writes
that path into every store's ``extra_settings.Setting`` row on each
``migrate``. This module is the address the data uses: it never moves.
"""

from __future__ import annotations

import math
from decimal import Decimal


def validate_xp_per_level_setting(value: object) -> bool:
    """django-extra-settings validator for ``LOYALTY_XP_PER_LEVEL``.

    Level calculation divides ``total_xp`` by this value, so zero or a
    negative number is unusable.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate_referral_setting(value: object) -> bool:
    """django-extra-settings validator for ``LOYALTY_REFERRAL_*``: whole
    points, or friends, from 0 up.

    Not named by the settings yet: a validator ships one release before its
    path is attached (``docs/store-features.md``). Until then
    ``loyalty.referrals.current_terms`` reads a negative amount as off.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_redemption_ratio_setting(value: object) -> bool:
    """django-extra-settings validator for ``LOYALTY_REDEMPTION_RATIO_*``.

    Points redemption divides ``points_amount`` by this ratio, so zero
    or a negative number would raise ``ZeroDivisionError`` or credit a
    negative discount.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite() and value > 0
    if isinstance(value, int | float):
        return math.isfinite(value) and value > 0
    return False


__all__ = [
    "validate_redemption_ratio_setting",
    "validate_referral_setting",
    "validate_xp_per_level_setting",
]
