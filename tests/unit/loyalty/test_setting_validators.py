"""Validators for loyalty store settings (``LOYALTY_XP_PER_LEVEL`` and
``LOYALTY_REDEMPTION_RATIO_*``)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from extra_settings.models import Setting

from loyalty.setting_validators import (
    validate_redemption_ratio_setting,
    validate_xp_per_level_setting,
)


def _default_entry(name: str) -> dict:
    return next(
        e for e in settings.EXTRA_SETTINGS_DEFAULTS if e["name"] == name
    )


@pytest.mark.parametrize(
    ("name", "expected_validator"),
    [
        (
            "LOYALTY_XP_PER_LEVEL",
            "loyalty.setting_validators.validate_xp_per_level_setting",
        ),
        (
            "LOYALTY_REDEMPTION_RATIO_EUR",
            "loyalty.setting_validators.validate_redemption_ratio_setting",
        ),
        (
            "LOYALTY_REDEMPTION_RATIO_USD",
            "loyalty.setting_validators.validate_redemption_ratio_setting",
        ),
    ],
)
def test_loyalty_settings_declare_validators(name, expected_validator):
    assert _default_entry(name).get("validator") == expected_validator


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


@pytest.mark.django_db
@pytest.mark.parametrize("bad_value", [0, -10])
def test_xp_per_level_setting_row_refuses_non_positive(bad_value):
    row = Setting(
        name="LOYALTY_XP_PER_LEVEL",
        value_type=Setting.TYPE_INT,
        value=bad_value,
        validator=_default_entry("LOYALTY_XP_PER_LEVEL")["validator"],
    )
    with pytest.raises(ValidationError):
        row.validate()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "setting_name",
    ["LOYALTY_REDEMPTION_RATIO_EUR", "LOYALTY_REDEMPTION_RATIO_USD"],
)
@pytest.mark.parametrize("bad_value", [Decimal(0), Decimal("-5.0")])
def test_redemption_ratio_setting_row_refuses_non_positive(
    setting_name, bad_value
):
    row = Setting(
        name=setting_name,
        value_type=Setting.TYPE_DECIMAL,
        value=bad_value,
        validator=_default_entry(setting_name)["validator"],
    )
    with pytest.raises(ValidationError):
        row.validate()
