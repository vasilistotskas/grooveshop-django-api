"""Validators of the cart's store settings."""

from __future__ import annotations

#: A week later the shopper has moved on, and more than a few reminders
#: about one cart is harassment.
MAX_REMINDER_HOURS = 7 * 24
MAX_REMINDERS = 5


def validate_reminder_hours_setting(value: object) -> bool:
    """django-extra-settings validator for
    ``CHECKOUT_ABANDONMENT_REMINDER_HOURS``: whole hours after the checkout,
    each later than the one before. An empty list sends no reminder."""
    return (
        isinstance(value, list)
        and len(value) <= MAX_REMINDERS
        and all(
            isinstance(hours, int)
            and not isinstance(hours, bool)
            and 1 <= hours <= MAX_REMINDER_HOURS
            for hours in value
        )
        and value == sorted(set(value))
    )
