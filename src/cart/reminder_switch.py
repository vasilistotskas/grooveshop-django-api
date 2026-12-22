"""Whether the store sends checkout reminders at all.

What the store decides, apart from what ``cart.checkout_reminder`` does with
it: ``tenant.features`` tells the storefront, and may not reach the cart's
services for it.
"""

from __future__ import annotations

from core import store_settings
from emails import send

REMINDER_EMAIL = "cart.checkout_abandoned"
HOURS_SETTING = "CHECKOUT_ABANDONMENT_REMINDER_HOURS"


def reminder_hours() -> list[int]:
    """The store's reminder steps, in hours after the checkout."""
    return store_settings.store_setting(HOURS_SETTING)


def reminders_are_sent() -> bool:
    """Whether the store sends reminders at all: it has a step, its cart is
    on and it did not switch the email off. The storefront reads the answer
    as ``TenantConfig.preferences.checkoutReminders``."""
    return bool(reminder_hours()) and send.is_type_on(REMINDER_EMAIL)
