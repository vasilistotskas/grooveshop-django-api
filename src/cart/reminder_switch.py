"""Whether the store sends checkout reminders at all, and for how long what
they need is kept.

What the store decides and the limits on it, apart from what
``cart.checkout_reminder`` does with them: ``tenant.features`` tells the
storefront and ``page_config.legal_disclosures`` the privacy policy, and
neither may reach the cart's services for it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from django.conf import settings

from core import store_settings
from emails import send

REMINDER_EMAIL = "cart.checkout_abandoned"
#: The email that tells a guest of their consent before any reminder.
NOTICE_EMAIL = "cart.reminder_consent_notice"
HOURS_SETTING = "CHECKOUT_ABANDONMENT_REMINDER_HOURS"

#: How long an address a guest typed waits for another sequence, unless it
#: ordered since; and how long the proof of its consent, which says so, is
#: kept: as long as the newsletter keeps a sign-up nobody confirmed.
GUEST_SEQUENCE_REST = timedelta(days=30)


def reminder_hours() -> list[int]:
    """The store's reminder steps, in hours after the checkout."""
    return store_settings.store_setting(HOURS_SETTING)


def reminders_are_sent() -> bool:
    """Whether the store sends reminders at all: it has a step, its cart is
    on and it did not switch the email off. The storefront reads the answer
    as ``TenantConfig.preferences.checkoutReminders``."""
    return bool(reminder_hours()) and send.is_type_on(REMINDER_EMAIL)


def reminded_for(hours: Sequence[int]) -> timedelta:
    """How long after the checkout a reminder can still go out: the last
    step's hours and its catch-up time. What is kept for the reminders is
    kept no longer (``cart.checkout_reminder.ended_visits``), and the privacy
    policy says so."""
    return timedelta(
        hours=hours[-1] + settings.CHECKOUT_REMINDER_CATCH_UP_HOURS
    )
