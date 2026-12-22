"""When ACS is asked about a shipment next (``AcsShipment.next_poll_at``).

A parcel ACS knows is asked about on every ``poll-acs-tracking`` run. ACS
knows a voucher only from the parcel's first scan and answers "no such
shipment" until then, which can take days, so a voucher it does not know
is asked about less and less often: after a fraction of the time it has
not known it (``ACS_UNKNOWN_VOUCHER_BACKOFF_DIVISOR``), never more often
than the runs and never less often than
``ACS_UNKNOWN_VOUCHER_MAX_POLL_INTERVAL_MINUTES``. A parcel on its way back
to the store takes days, and is asked about every
``RETURNING_PARCEL_POLL_HOURS``.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.conf import settings


def poll_interval() -> timedelta:
    """Time between two ``poll-acs-tracking`` runs."""
    return timedelta(minutes=settings.ACS_TRACKING_POLL_EVERY_MINUTES)


def next_poll_at(
    *, now: datetime, unknown_since: datetime | None, returning: bool
) -> datetime:
    """When to ask ACS again about a shipment polled at ``now``.

    ``unknown_since`` is when ACS first answered that it does not know
    the voucher, ``None`` once it knows it. ``returning``: the parcel is
    on its way back to the store.
    """
    if returning:
        return now + timedelta(hours=settings.RETURNING_PARCEL_POLL_HOURS)
    interval = poll_interval()
    if unknown_since is None:
        return now + interval
    wait = (now - unknown_since) / settings.ACS_UNKNOWN_VOUCHER_BACKOFF_DIVISOR
    ceiling = timedelta(
        minutes=settings.ACS_UNKNOWN_VOUCHER_MAX_POLL_INTERVAL_MINUTES
    )
    return now + min(max(wait, interval), ceiling)


def batch_capacity() -> int:
    """Polls one run can dispatch and see start before the next run.

    The run spaces its polls ``ACS_POLL_DISPATCH_SPACING_SECONDS`` apart,
    what the poll slots serve, and the last one may still wait
    ``ACS_SLOT_WAIT_SECONDS`` for a slot, so this many fit in the interval
    with that wait to spare: the next run never selects a poll of this one
    that is still queued.
    """
    usable = poll_interval().total_seconds() - settings.ACS_SLOT_WAIT_SECONDS
    return max(int(usable // settings.ACS_POLL_DISPATCH_SPACING_SECONDS), 0)
