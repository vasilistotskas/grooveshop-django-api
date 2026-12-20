"""Dispatch cutoff, business-day and Greek-holiday arithmetic.

Dates are chosen against the real calendar: 2026-10-05 is a Monday,
Orthodox Easter 2026 is 12 April, and Athens is UTC+3 in October (EEST),
UTC+2 in December (EET).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from shipping.delivery import (
    DeliveryEstimate,
    add_business_days,
    dispatch_date,
    dispatch_day_ends,
    estimated_delivery,
    greek_holidays,
    is_business_day,
    orthodox_easter,
    parse_cutoff,
)
from shipping.models import ShippingRate

CUTOFF = time(15, 0)


def _rate(max_days: int | None) -> ShippingRate:
    return ShippingRate(
        delivery_days_min=None if max_days is None else 1,
        delivery_days_max=max_days,
    )


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.mark.parametrize(
    ("year", "expected"),
    [
        (2024, date(2024, 5, 5)),
        (2025, date(2025, 4, 20)),
        (2026, date(2026, 4, 12)),
        (2027, date(2027, 5, 2)),
    ],
)
def test_orthodox_easter(year, expected):
    assert orthodox_easter(year) == expected


def test_greek_holidays_include_movable_and_fixed_days():
    holidays = greek_holidays(2026)
    assert date(2026, 2, 23) in holidays  # Clean Monday
    assert date(2026, 4, 10) in holidays  # Good Friday
    assert date(2026, 4, 13) in holidays  # Easter Monday
    assert date(2026, 6, 1) in holidays  # Whit Monday
    assert date(2026, 10, 28) in holidays  # Ochi Day


def test_weekend_and_holiday_are_not_business_days():
    assert is_business_day(date(2026, 10, 5))  # Monday
    assert not is_business_day(date(2026, 10, 10))  # Saturday
    assert not is_business_day(date(2026, 10, 28))  # Wednesday holiday


def test_add_business_days_skips_weekend_and_easter():
    # Thu 9 Apr + 1: Good Friday, weekend, Easter Monday are skipped.
    assert add_business_days(date(2026, 4, 9), 1) == date(2026, 4, 14)


class TestDispatchDate:
    def test_before_cutoff_on_a_business_day_ships_same_day(self):
        # 10:00 EEST Monday
        assert dispatch_date(_utc(2026, 10, 5, 7, 0), CUTOFF) == date(
            2026, 10, 5
        )

    def test_exactly_at_cutoff_misses_it(self):
        # 15:00 EEST Monday
        assert dispatch_date(_utc(2026, 10, 5, 12, 0), CUTOFF) == date(
            2026, 10, 6
        )

    def test_one_minute_before_cutoff_makes_it(self):
        # 14:59 EEST Monday
        assert dispatch_date(_utc(2026, 10, 5, 11, 59), CUTOFF) == date(
            2026, 10, 5
        )

    def test_summer_offset_pushes_a_utc_morning_order_past_cutoff(self):
        # 12:30 UTC reads as before 15:00 naively, but is 15:30 in Athens.
        assert dispatch_date(_utc(2026, 10, 5, 12, 30), CUTOFF) == date(
            2026, 10, 6
        )

    def test_winter_offset_keeps_the_same_utc_time_before_cutoff(self):
        # 12:30 UTC is 14:30 EET on Monday 7 Dec.
        assert dispatch_date(_utc(2026, 12, 7, 12, 30), CUTOFF) == date(
            2026, 12, 7
        )

    def test_late_evening_utc_is_already_tomorrow_in_athens(self):
        # 22:30 UTC Sunday = 01:30 Monday in Athens: a business day,
        # before cutoff, so it ships Monday (not Tuesday).
        assert dispatch_date(_utc(2026, 10, 4, 22, 30), CUTOFF) == date(
            2026, 10, 5
        )

    def test_friday_after_cutoff_ships_monday(self):
        # 16:00 EEST Friday 9 Oct
        assert dispatch_date(_utc(2026, 10, 9, 13, 0), CUTOFF) == date(
            2026, 10, 12
        )

    def test_saturday_ships_monday(self):
        assert dispatch_date(_utc(2026, 10, 10, 8, 0), CUTOFF) == date(
            2026, 10, 12
        )

    def test_holiday_is_skipped(self):
        # Tue 27 Oct after cutoff -> Wed 28 is Ochi Day -> Thu 29.
        assert dispatch_date(_utc(2026, 10, 27, 14, 0), CUTOFF) == date(
            2026, 10, 29
        )

    def test_year_boundary_after_cutoff_skips_new_year_holiday(self):
        # Thu 31 Dec 2026 16:00 EET: next day is 1 Jan (holiday), then
        # Sat/Sun, so dispatch is Mon 4 Jan.
        assert dispatch_date(_utc(2026, 12, 31, 14, 0), CUTOFF) == date(
            2027, 1, 4
        )

    def test_clocks_going_back_move_the_same_utc_time_before_cutoff(self):
        # Fri 23 Oct 12:30 UTC is 15:30 EEST: after cutoff -> Monday.
        # Mon 26 Oct 12:30 UTC is 14:30 EET (clocks went back Sun 25):
        # before cutoff -> ships that day.
        assert dispatch_date(_utc(2026, 10, 23, 12, 30), CUTOFF) == date(
            2026, 10, 26
        )
        assert dispatch_date(_utc(2026, 10, 26, 12, 30), CUTOFF) == date(
            2026, 10, 26
        )

    def test_clocks_going_forward_move_the_same_utc_time_past_cutoff(self):
        # Fri 27 Mar 12:30 UTC is 14:30 EET: ships Friday.
        # Mon 30 Mar 12:30 UTC is 15:30 EEST (clocks went forward Sun
        # 29): after cutoff -> Tuesday.
        assert dispatch_date(_utc(2026, 3, 27, 12, 30), CUTOFF) == date(
            2026, 3, 27
        )
        assert dispatch_date(_utc(2026, 3, 30, 12, 30), CUTOFF) == date(
            2026, 3, 31
        )

    def test_no_cutoff_ships_same_day_even_late(self):
        assert dispatch_date(_utc(2026, 10, 5, 20, 0), None) == date(
            2026, 10, 5
        )


class TestEstimatedDelivery:
    """The date, and the moment it stops holding: the first moment
    whose dispatch day is a later one."""

    def test_before_the_cutoff_it_holds_until_that_cutoff(self):
        # Mon 10:00 EEST, dispatch Mon, +2 -> Wed; Mon 15:00 EEST.
        assert estimated_delivery(
            _rate(2), _utc(2026, 10, 5, 7, 0), CUTOFF
        ) == DeliveryEstimate(
            date=date(2026, 10, 7), valid_until=_utc(2026, 10, 5, 12, 0)
        )

    def test_after_the_cutoff_it_holds_until_the_next_days_cutoff(self):
        # Mon 15:30 EEST, dispatch Tue, +2 -> Thu; Tue 15:00 EEST.
        assert estimated_delivery(
            _rate(2), _utc(2026, 10, 5, 12, 30), CUTOFF
        ) == DeliveryEstimate(
            date=date(2026, 10, 8), valid_until=_utc(2026, 10, 6, 12, 0)
        )

    def test_friday_after_the_cutoff_holds_over_the_weekend(self):
        # Fri 9 Oct 16:00 EEST, dispatch Mon 12, +2 -> Wed 14; every
        # moment of the weekend dispatches Monday, so it holds until
        # Monday's cutoff.
        assert estimated_delivery(
            _rate(2), _utc(2026, 10, 9, 13, 0), CUTOFF
        ) == DeliveryEstimate(
            date=date(2026, 10, 14), valid_until=_utc(2026, 10, 12, 12, 0)
        )

    def test_friday_after_cutoff_across_spring_clock_change(self):
        # Fri 26 Mar 2027 14:00 UTC is 16:00 EET (UTC+2), after cutoff.
        # Clocks spring forward on Sun 28 Mar at 03:00 EET -> 04:00 EEST,
        # so dispatch Mon 29 Mar (+2 -> Wed 31 Mar) holds until
        # Mon 15:00 EEST (12:00 UTC, UTC+3).
        estimate = estimated_delivery(
            _rate(2), _utc(2027, 3, 26, 14, 0), CUTOFF
        )
        assert estimate is not None
        assert estimate == DeliveryEstimate(
            date=date(2027, 3, 31),
            valid_until=_utc(2027, 3, 29, 12, 0),
        )
        assert estimate.valid_until.utcoffset() == timedelta(hours=3)

    def test_friday_after_cutoff_across_autumn_clock_change(self):
        # Fri 23 Oct 2026 13:00 UTC is 16:00 EEST (UTC+3), after cutoff.
        # Clocks fall back on Sun 25 Oct at 04:00 EEST -> 03:00 EET, so
        # dispatch Mon 26 Oct (+2 skipping Wed 28 Ochi Day -> Thu 29 Oct)
        # holds until Mon 15:00 EET (13:00 UTC, UTC+2).
        estimate = estimated_delivery(
            _rate(2), _utc(2026, 10, 23, 13, 0), CUTOFF
        )
        assert estimate is not None
        assert estimate == DeliveryEstimate(
            date=date(2026, 10, 29),
            valid_until=_utc(2026, 10, 26, 13, 0),
        )
        assert estimate.valid_until.utcoffset() == timedelta(hours=2)

    def test_before_a_holiday_it_skips_the_holiday(self):
        # Clocks went back on Sun 25 Oct, so Tue 27 Oct 14:00 UTC is
        # 16:00 EET, after the cutoff: Wed 28 is Ochi Day, so dispatch
        # Thu 29, +1 -> Fri 30, holding until Thu 15:00 EET.
        assert estimated_delivery(
            _rate(1), _utc(2026, 10, 27, 14, 0), CUTOFF
        ) == DeliveryEstimate(
            date=date(2026, 10, 30), valid_until=_utc(2026, 10, 29, 13, 0)
        )

    def test_with_no_cutoff_it_holds_until_the_dispatch_days_midnight(self):
        # Mon 23:00 EEST ships Monday with no cutoff; Tuesday 00:00 EEST.
        assert estimated_delivery(
            _rate(2), _utc(2026, 10, 5, 20, 0), None
        ) == DeliveryEstimate(
            date=date(2026, 10, 7), valid_until=_utc(2026, 10, 5, 21, 0)
        )

    def test_zero_days_delivers_on_dispatch_day(self):
        estimate = estimated_delivery(_rate(0), _utc(2026, 10, 5, 7, 0), CUTOFF)
        assert estimate is not None
        assert estimate.date == date(2026, 10, 5)

    def test_rate_without_an_estimate_gives_none(self):
        assert (
            estimated_delivery(_rate(None), _utc(2026, 10, 5, 7, 0), CUTOFF)
            is None
        )

    def test_no_rate_gives_none(self):
        assert estimated_delivery(None, _utc(2026, 10, 5, 7, 0), CUTOFF) is None


class TestDispatchDayEnds:
    """``dispatch_day_ends`` is the boundary ``dispatch_date`` draws:
    the moment before it gives the day, the moment at it the next one."""

    @pytest.mark.parametrize(
        ("placed_at", "cutoff"),
        [
            (_utc(2026, 10, 5, 7, 0), CUTOFF),  # Mon morning
            (_utc(2026, 10, 9, 13, 0), CUTOFF),  # Fri after the cutoff
            (_utc(2026, 10, 10, 8, 0), CUTOFF),  # Saturday
            (_utc(2026, 10, 27, 14, 0), CUTOFF),  # eve of Ochi Day
            (_utc(2026, 4, 9, 13, 0), CUTOFF),  # Thu before Easter
            (_utc(2026, 12, 31, 14, 0), CUTOFF),  # New Year's Eve
            (_utc(2026, 10, 5, 20, 0), None),  # no cutoff
            (_utc(2026, 10, 9, 20, 0), None),  # Friday night, no cutoff
            (_utc(2027, 3, 26, 14, 0), CUTOFF),  # Fri before spring DST
            (_utc(2026, 10, 23, 13, 0), CUTOFF),  # Fri before autumn DST
        ],
    )
    def test_the_day_holds_up_to_it_and_not_at_it(self, placed_at, cutoff):
        day = dispatch_date(placed_at, cutoff)
        ends = dispatch_day_ends(day, cutoff)

        assert ends > placed_at
        assert dispatch_date(ends - timedelta(microseconds=1), cutoff) == day
        assert dispatch_date(ends, cutoff) > day


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("15:00", time(15, 0)), ("09:05", time(9, 5)), ("", None), (None, None)],
)
def test_parse_cutoff(raw, expected):
    assert parse_cutoff(raw) == expected
