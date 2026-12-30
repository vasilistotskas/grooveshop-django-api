"""The validators of ``loyalty``'s store settings, at a permanent address.

``src/settings/store_settings.py`` names each store setting's validator by a
dotted path, and ``tenant.settings_metadata.sync_setting_metadata`` writes
that path into every store's ``extra_settings.Setting`` row on each
``migrate``. This module is the address the data uses: it never moves.
"""

from __future__ import annotations

import math
from decimal import Decimal

from django.conf import settings

from core import setting_validators

#: The most points one ``PointsTransaction`` holds, its column's limit.
MAX_POINTS = 2_147_483_647


def validate_streak_days(value: object) -> bool:
    return (
        setting_validators.validate_whole_from_one_setting(value)
        and isinstance(value, int)
        and value <= settings.LOYALTY_STREAK_MAX_DAYS
    )


def validate_streak_grace(value: object) -> bool:
    return (
        setting_validators.validate_whole_from_zero_setting(value)
        and isinstance(value, int)
        and value <= settings.LOYALTY_STREAK_MAX_GRACE_DAYS
    )


def validate_xp_per_level_setting(value: object) -> bool:
    """django-extra-settings validator for ``LOYALTY_XP_PER_LEVEL``.

    Level calculation divides ``total_xp`` by this value, so zero or a
    negative number is unusable.
    """
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate_referral_setting(value: object) -> bool:
    """django-extra-settings validator for ``LOYALTY_REFERRAL_*``,
    ``LOYALTY_QUIZ_*`` and ``LOYALTY_STREAK_POINTS``: whole numbers from 0 to
    ``MAX_POINTS``."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_POINTS
    )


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
    "validate_streak_days",
    "validate_streak_grace",
    "validate_xp_per_level_setting",
]
