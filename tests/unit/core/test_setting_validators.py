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

#: The settings each function is for. Their declarations name it one release
#: after the function is live: a path is written into every store's row before
#: the release that has the function serves (``docs/store-features.md``).
FROM_THE_NEXT_RELEASE = {
    validate_whole_from_one_setting: {
        "ABANDONED_CART_CLEANUP_DAYS",
        "CART_ABANDONED_HOURS",
        "CONTACT_ATTACHMENTS_MAX_COUNT",
        "CONTACT_ATTACHMENTS_MAX_MB",
        "INACTIVE_USER_THRESHOLD_DAYS",
        "MYDATA_REQUEST_TIMEOUT_SECONDS",
        "OLD_GUEST_CART_CLEANUP_DAYS",
        "SEARCH_MAX_LIMIT",
    },
    validate_whole_from_zero_setting: {
        "ADMIN_LOG_RETENTION_DAYS",
        "CONTACT_ATTACHMENTS_RETENTION_DAYS",
        "CONTACT_RETENTION_DAYS",
        "GIFT_CARD_EXPIRY_REMINDER_DAYS",
        "GIFT_CARD_VALIDITY_DAYS",
        "LOYALTY_NEW_CUSTOMER_BONUS_POINTS",
        "LOYALTY_POINTS_EXPIRATION_DAYS",
        "MYDATA_ISSUER_BRANCH",
        "ORDER_AUTO_CANCEL_FAILED_PAYMENT_MINUTES",
        "ORDER_FOLLOW_UP_DAYS",
        "ORDER_MAX_UNPAID_ONLINE_ORDERS",
        "ORDER_UNPAID_ONLINE_ALERT_THRESHOLD",
        "REENGAGEMENT_EMAIL_COOLDOWN_DAYS",
        "REENGAGEMENT_EMAIL_MAX_COUNT",
    },
    validate_amount_from_zero_setting: {
        "GIFT_CARD_STAFF_DAILY_LIMIT",
        "GIFT_CARD_STAFF_ISSUE_LIMIT",
        "LOYALTY_POINTS_FACTOR",
    },
    validate_amount_above_zero_setting: {
        "GIFT_CARD_MAX_AMOUNT",
        "GIFT_CARD_MIN_AMOUNT",
    },
}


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


@pytest.mark.parametrize("validator", FROM_THE_NEXT_RELEASE)
def test_the_path_a_declaration_will_name_is_the_function(validator):
    path = f"core.setting_validators.{validator.__name__}"

    assert import_function(path) is validator


def test_every_number_setting_has_a_validator_or_one_for_the_next_release():
    """A new number setting is declared with its validator, or listed here."""
    declared = {e["name"]: e for e in settings.EXTRA_SETTINGS_DEFAULTS}
    waiting = {
        name: validator
        for validator, names in FROM_THE_NEXT_RELEASE.items()
        for name in names
    }

    assert {
        name
        for name, entry in declared.items()
        if entry["type"] in {"int", "decimal"}
        and "validator" not in entry
        and "choices" not in entry
    } == set(waiting)
    assert [
        name
        for name, validator in waiting.items()
        if not validator(declared[name]["value"])
    ] == []
