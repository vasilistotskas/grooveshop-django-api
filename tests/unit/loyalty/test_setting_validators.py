"""Validators for loyalty store settings (``LOYALTY_XP_PER_LEVEL`` and
``LOYALTY_REDEMPTION_RATIO_*``)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from loyalty.setting_validators import (
    validate_redemption_ratio_setting,
    validate_xp_per_level_setting,
)


@pytest.mark.parametrize("value", [1, 100, 1000])
def test_xp_per_level_validator_accepts_positive_ints(value):
    assert validate_xp_per_level_setting(value) is True


@pytest.mark.parametrize("value", [0, -1, -100, True, False, None, "100", 1.5])
def test_xp_per_level_validator_refuses_non_positive_or_wrong_type(value):
    assert validate_xp_per_level_setting(value) is False


@pytest.mark.parametrize(
    "value",
    [Decimal("0.01"), Decimal("100.0"), 1, 100, 100.0],
)
def test_redemption_ratio_validator_accepts_positive_numbers(value):
    assert validate_redemption_ratio_setting(value) is True


@pytest.mark.parametrize(
    "value",
    [
        Decimal(0),
        Decimal(-1),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        0,
        -10,
        0.0,
        -0.5,
        float("nan"),
        float("inf"),
        True,
        False,
        None,
        "100",
    ],
)
def test_redemption_ratio_validator_refuses_non_positive_or_invalid(value):
    assert validate_redemption_ratio_setting(value) is False
