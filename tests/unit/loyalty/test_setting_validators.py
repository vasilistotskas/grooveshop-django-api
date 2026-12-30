"""Validators for loyalty store settings (``LOYALTY_XP_PER_LEVEL``,
``LOYALTY_REDEMPTION_RATIO_*`` and ``LOYALTY_REFERRAL_*``)."""

from __future__ import annotations

from decimal import Decimal
from runpy import run_path

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from extra_settings.models import Setting

from core.store_settings import store_setting
from loyalty.setting_validators import (
    validate_redemption_ratio_setting,
    validate_referral_setting,
    validate_streak_days,
    validate_streak_grace,
    validate_xp_per_level_setting,
)
from tenant.settings_metadata import sync_setting_metadata


@pytest.mark.parametrize(
    ("name", "refused", "accepted"),
    [
        ("LOYALTY_XP_PER_LEVEL", 0, 500),
        ("LOYALTY_XP_PER_LEVEL", -1, 500),
        ("LOYALTY_REDEMPTION_RATIO_EUR", Decimal(0), Decimal(50)),
        ("LOYALTY_REDEMPTION_RATIO_USD", Decimal(0), Decimal(50)),
        ("LOYALTY_REFERRAL_REFERRER_POINTS", -1, 0),
        ("LOYALTY_REFERRAL_FRIEND_POINTS", -1, 50),
        ("LOYALTY_REFERRAL_MAX_FRIENDS", -1, 5),
        ("LOYALTY_STREAK_POINTS", -1, 0),
        ("LOYALTY_STREAK_DAYS", 0, 7),
        ("LOYALTY_STREAK_GRACE_DAYS", -1, 1),
    ],
)
def test_a_store_saves_only_a_usable_value(name, refused, accepted):
    """``full_clean`` is what the admin's form runs before saving, against
    the validator path on the store's own row."""
    row = Setting.objects.get(name=name)
    row.value = refused

    with pytest.raises(ValidationError) as error:
        row.full_clean()

    assert f"Invalid value for setting {name!r}" in error.value.messages[0]

    row.value = accepted
    row.full_clean()
    row.save()

    assert store_setting(name) == accepted


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "lowest", "highest"),
    [
        ("LOYALTY_STREAK_DAYS", 1, settings.LOYALTY_STREAK_MAX_DAYS),
        (
            "LOYALTY_STREAK_GRACE_DAYS",
            0,
            settings.LOYALTY_STREAK_MAX_GRACE_DAYS,
        ),
    ],
)
def test_streak_setting_bounds_are_enforced_by_declared_validator(
    name, lowest, highest
):
    """The declared validator on the row accepts both ends of the range and
    refuses one below and one above with extra-settings' validation message."""
    sync_setting_metadata()
    row = Setting.objects.get(name=name)

    for accepted in (lowest, highest):
        row.value = accepted
        row.full_clean()
        row.save()
        assert store_setting(name) == accepted

    for refused in (lowest - 1, highest + 1):
        row.value = refused
        with pytest.raises(ValidationError) as error:
            row.full_clean()
        assert f"Invalid value for setting {name!r}" in error.value.messages[0]


@pytest.mark.parametrize("value", [1, 100, 1000])
def test_xp_per_level_validator_accepts_positive_ints(value):
    assert validate_xp_per_level_setting(value) is True


@pytest.mark.parametrize("value", [0, -1, -100, True, False, None, "100", 1.5])
def test_xp_per_level_validator_refuses_non_positive_or_wrong_type(value):
    assert validate_xp_per_level_setting(value) is False


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        (0, True),
        (50, True),
        (2_147_483_647, True),
        (2_147_483_648, False),
        (-1, False),
        (True, False),
        (None, False),
        ("50", False),
        (1.5, False),
    ],
)
def test_referral_validator_accepts_whole_numbers_from_zero(value, accepted):
    assert validate_referral_setting(value) is accepted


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


@pytest.mark.parametrize(
    ("validator", "value", "accepted"),
    [
        (validate_streak_days, 0, False),
        (validate_streak_days, 1, True),
        (validate_streak_days, settings.LOYALTY_STREAK_MAX_DAYS, True),
        (validate_streak_days, settings.LOYALTY_STREAK_MAX_DAYS + 1, False),
        (validate_streak_grace, -1, False),
        (validate_streak_grace, 0, True),
        (validate_streak_grace, settings.LOYALTY_STREAK_MAX_GRACE_DAYS, True),
        (
            validate_streak_grace,
            settings.LOYALTY_STREAK_MAX_GRACE_DAYS + 1,
            False,
        ),
    ],
)
def test_the_longest_run_a_store_may_set(validator, value, accepted):
    assert validator(value) is accepted


def test_retention_must_outlast_the_longest_run(monkeypatch):
    longest = (
        settings.LOYALTY_STREAK_MAX_DAYS
        + settings.LOYALTY_STREAK_MAX_GRACE_DAYS
    )
    monkeypatch.setenv("LOYALTY_STREAK_RETENTION_DAYS", str(longest))
    with pytest.raises(
        ImproperlyConfigured, match="LOYALTY_STREAK_RETENTION_DAYS"
    ):
        run_path(str(settings.SRC_DIR / "settings" / "domain.py"))
