"""How many campaign mails a store may still send today
(``NEWSLETTER_DAILY_LIMIT``), so that a campaign never uses up the day's
allowance its order mail lives on too."""

from __future__ import annotations

import math
from datetime import UTC, datetime, time, timedelta

from django.utils import timezone

from core.store_settings import store_setting
from newsletter.models import CampaignRecipient

#: When a campaign goes on after a day's limit, in the store's time.
GOES_ON_AT = time(10)


def limit() -> int | None:
    """The store's limit; None for none (``0``)."""
    return int(store_setting("NEWSLETTER_DAILY_LIMIT")) or None


def room(now: datetime) -> int | None:
    """How many more may go out now; None without a limit.

    Resend's day is UTC's (https://resend.com/docs/api-reference/rate-limit)
    and the store's its own, so the count starts at the earlier of the two
    midnights: neither day gets more than the limit. A mail whose outcome is
    not known counts.
    """
    allowed = limit()
    if allowed is None:
        return None
    local = timezone.localtime(now)
    starts = min(
        moment.replace(hour=0, minute=0, second=0, microsecond=0)
        for moment in (local, now.astimezone(UTC))
    )
    used = CampaignRecipient.objects.filter(attempted_at__gte=starts).count()
    return max(allowed - used, 0)


def goes_on_at(now: datetime) -> datetime:
    """The next 10:00 in the store's time."""
    local = timezone.localtime(now)
    today = datetime.combine(local, GOES_ON_AT, tzinfo=local.tzinfo)
    if local < today:
        return today
    return datetime.combine(
        local + timedelta(days=1), GOES_ON_AT, tzinfo=local.tzinfo
    )


def days_for(count: int, now: datetime) -> int:
    """On how many days *count* mails go out, when nothing else does."""
    allowed, left = limit(), room(now)
    if allowed is None or left is None:
        return 1
    return bool(left) + math.ceil(max(count - left, 0) / allowed)
