"""The validators of the plain number settings (``core.setting_validators``)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.conf import settings
from extra_settings.utils import import_function

from core.setting_validators import (
    validate_amount_above_zero_setting,
    validate_amount_from_zero_setting,
    validate_whole_from_one_setting,
    validate_whole_from_zero_setting,
)


@pytest.mark.parametrize(
    ("validator", "accepted", "refused"),
    [
        (validate_whole_from_zero_setting, [0, 1, 1825], [-1, 1.5, "1", None]),
        (validate_whole_from_one_setting, [1, 30], [0, -1, 1.5, "1", None]),
        (
            validate_amount_from_zero_setting,
            [0, 1.5, Decimal("0.01")],
            [-1, Decimal("-0.01"), Decimal("NaN"), float("inf"), "1", None],
        ),
        (
            validate_amount_above_zero_setting,
            [Decimal("0.01"), 500],
            [0, Decimal(0), -5, Decimal("NaN"), "5", None],
        ),
    ],
)
def test_what_each_validator_takes(validator, accepted, refused):
    assert [validator(value) for value in accepted] == [True] * len(accepted)
    # ``True`` is an ``int`` to Python, never a number a person typed.
    assert [validator(value) for value in [*refused, True]] == [False] * (
        len(refused) + 1
    )


@pytest.mark.django_db
def test_every_number_setting_names_a_validator_that_takes_its_default():
    """A new number setting is declared with its validator, or its choices."""
    numbers = [
        entry
        for entry in settings.EXTRA_SETTINGS_DEFAULTS
        if entry["type"] in {"int", "decimal"} and "choices" not in entry
    ]

    assert [e["name"] for e in numbers if "validator" not in e] == []
    assert [
        entry["name"]
        for entry in numbers
        if not import_function(entry["validator"])(entry["value"])
    ] == []


def test_a_period_that_deletes_carts_is_never_zero():
    declared = {e["name"]: e for e in settings.EXTRA_SETTINGS_DEFAULTS}
    validator = import_function(
        declared["OLD_GUEST_CART_CLEANUP_DAYS"]["validator"]
    )

    assert not validator(0)
    assert validator(1)
