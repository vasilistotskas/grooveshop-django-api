"""How many campaign mails a store may still send today
(``NEWSLETTER_DAILY_LIMIT``), so that a campaign never uses up the day's
allowance its order mail lives on too."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime, time, timedelta

from django.utils import timezone

from core.store_settings import store_setting
from newsletter.models import CampaignRecipient, NewsletterCampaign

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
    used = CampaignRecipient.objects.filter(
        attempted_at__gte=_starts(now)
    ).count()
    return max(allowed - used, 0)


def _starts(now: datetime) -> datetime:
    return min(
        moment.replace(hour=0, minute=0, second=0, microsecond=0)
        for moment in (timezone.localtime(now), now.astimezone(UTC))
    )


def takes_repeat(attempts: Iterable[datetime | None], now: datetime) -> bool:
    """Whether an uncertain batch, last sent at *attempts*, may be sent again
    today. The provider may take the repeat as today's mail, so what an
    earlier day counted needs room today; what today counted has it."""
    left = room(now)
    if left is None:
        return True
    starts = _starts(now)
    return left >= sum(at is None or at < starts for at in attempts)


def goes_on_at(now: datetime) -> datetime:
    """The next 10:00 in the store's time."""
    local = timezone.localtime(now)
    today = datetime.combine(local, GOES_ON_AT, tzinfo=local.tzinfo)
    if local < today:
        return today
    return datetime.combine(
        local + timedelta(days=1), GOES_ON_AT, tzinfo=local.tzinfo
    )


def waits_until(campaign: NewsletterCampaign, now: datetime) -> datetime | None:
    """When a campaign goes on that has used up the day's mails, the store's
    limit or the provider's; None when it does not wait for that."""
    if campaign.status != NewsletterCampaign.Status.SENDING:
        return None
    due = campaign.next_batch_at
    return due if due == goes_on_at(now) else None


def last_batch_at(count: int, starts: datetime) -> datetime:
    """When the last of *count* mails goes out, if they start at *starts* and
    nothing else does: the same moment, or the 10:00 of a later day."""
    later = days_for(count, starts) - bool(room(starts) or limit() is None)
    if later <= 0:
        return starts
    return goes_on_at(starts) + timedelta(days=later - 1)


def days_for(count: int, now: datetime) -> int:
    """On how many days *count* mails go out, when nothing else does."""
    allowed, left = limit(), room(now)
    if allowed is None or left is None:
        return 1
    return bool(left) + math.ceil(max(count - left, 0) / allowed)
