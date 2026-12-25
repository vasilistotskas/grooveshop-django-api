"""Days as a person reads them, in the shop's time."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from django.utils import timezone


def last_day(end: datetime) -> date:
    """The last day something that ends at *end* can still be used.

    It is over at *end* itself, so one that ends at 00:00 has the day before
    as its last: "until 31 December" for an end of 1 January 00:00, as the
    storefront says it (``lastMoment``). Any other hour names its own day. Every
    text that gives an end as a day reads this; one that gives the hour too
    shows the moment as it is.
    """
    # Taken off in UTC, where every step is as long as it says.
    before = end.astimezone(UTC) - timedelta(microseconds=1)
    return timezone.localtime(before, timezone.get_default_timezone()).date()
