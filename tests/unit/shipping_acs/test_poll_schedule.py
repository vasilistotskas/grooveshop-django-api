"""When ACS is asked about a shipment next (``shipping_acs.poll_schedule``).

ACS knows a voucher only from the parcel's first scan: production, every
shipment to 2026-12-03, the first event came a median 6.4 h after the
voucher, 28 h at the 90th percentile, 106 h at most. Until then a poll
every 15 minutes only reads "no such shipment" (django #897).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from shipping_acs.poll_schedule import (
    batch_capacity,
    next_poll_at,
    poll_interval,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def test_a_known_voucher_is_polled_every_run():
    assert poll_interval() == timedelta(minutes=15)
    assert (
        next_poll_at(now=NOW, unknown_since=None, returning=False)
        == NOW + poll_interval()
    )


def test_a_parcel_on_its_way_back_is_polled_every_six_hours():
    assert next_poll_at(
        now=NOW, unknown_since=None, returning=True
    ) == NOW + timedelta(hours=6)


def test_an_unknown_voucher_is_polled_every_run_at_first():
    since = NOW - timedelta(hours=2)
    assert (
        next_poll_at(now=NOW, unknown_since=since, returning=False)
        == NOW + poll_interval()
    )


def test_an_unknown_voucher_backs_off_with_the_time_unknown():
    assert next_poll_at(
        now=NOW, unknown_since=NOW - timedelta(hours=12), returning=False
    ) == NOW + timedelta(hours=1)
    assert next_poll_at(
        now=NOW, unknown_since=NOW - timedelta(hours=24), returning=False
    ) == NOW + timedelta(hours=2)


def test_an_unknown_voucher_is_still_polled_every_six_hours():
    assert next_poll_at(
        now=NOW, unknown_since=NOW - timedelta(days=10), returning=False
    ) == NOW + timedelta(hours=6)


def test_the_backoff_follows_its_settings(settings):
    settings.ACS_UNKNOWN_VOUCHER_BACKOFF_DIVISOR = 4
    settings.ACS_UNKNOWN_VOUCHER_MAX_POLL_INTERVAL_MINUTES = 60
    since = NOW - timedelta(hours=2)
    assert next_poll_at(
        now=NOW, unknown_since=since, returning=False
    ) == NOW + timedelta(minutes=30)
    since = NOW - timedelta(hours=8)
    assert next_poll_at(
        now=NOW, unknown_since=since, returning=False
    ) == NOW + timedelta(hours=1)


def test_a_run_dispatches_what_the_poll_slots_serve_before_the_next(
    settings,
):
    # 15 minutes, less the 10 s the last poll may wait for a slot, at the
    # measured 3.5 s a poll on the one poll slot.
    assert batch_capacity() == 254
    settings.ACS_POLL_DISPATCH_SPACING_SECONDS = 300
    assert batch_capacity() == 2
    # 600 s of polls and a 300 s slot wait do not fit in 900 s.
    settings.ACS_SLOT_WAIT_SECONDS = 301
    assert batch_capacity() == 1
