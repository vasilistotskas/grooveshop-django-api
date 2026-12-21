"""Delivery-date arithmetic: dispatch cutoff, business days, Greek holidays.

A parcel is *dispatched* on the first business day the store can hand it
to the carrier: the placement day when the order lands before
``DISPATCH_CUTOFF`` on a business day, otherwise the next business day.
It then travels ``ShippingRate.delivery_days_max`` business days.

"Business day" means Monday to Friday excluding Greek public holidays —
the carriers this platform integrates with (ACS, BOX NOW) run on that
calendar. Everything is evaluated in the store's local time
(``settings.TIME_ZONE``), so an order placed at 23:30 UTC in summer is
already "tomorrow" in Athens.

An estimate depends on the clock: it holds until its dispatch day ends
for new parcels, at that day's cutoff or, with none, at its midnight
(``DeliveryEstimate.valid_until``), so a cached answer that carries one
is kept no longer than that.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache

from django.utils import timezone

from core.store_settings import store_setting
from tenant.validators import validate_dispatch_cutoff_setting
lazy from shipping.models import ShippingRate

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DeliveryEstimate:
    """When a parcel sent at a given moment is expected, and until when
    that holds.

    ``date`` is the latest expected delivery day. ``valid_until`` is the
    first moment whose dispatch day is a later one, so ``date`` holds
    for a parcel sent at any moment before it and never at or after it.
    """

    date: date
    valid_until: datetime


def orthodox_easter(year: int) -> date:
    """Orthodox Easter Sunday (Gregorian date), Meeus' Julian algorithm.

    The +13 day Julian-to-Gregorian offset holds for 1900-2099.
    """
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=13)


@lru_cache(maxsize=32)
def greek_holidays(year: int) -> frozenset[date]:
    """Public holidays on which the carriers do not dispatch or deliver."""
    easter = orthodox_easter(year)
    fixed = [
        (1, 1),  # New Year
        (1, 6),  # Epiphany
        (3, 25),  # Independence Day
        (5, 1),  # Labour Day
        (8, 15),  # Dormition
        (10, 28),  # Ochi Day
        (12, 25),
        (12, 26),
    ]
    movable = [
        easter - timedelta(days=48),  # Clean Monday
        easter - timedelta(days=2),  # Good Friday
        easter + timedelta(days=1),  # Easter Monday
        easter + timedelta(days=50),  # Whit Monday
    ]
    return frozenset(date(year, m, d) for m, d in fixed) | frozenset(movable)


def is_business_day(day: date) -> bool:
    return day.weekday() < 5 and day not in greek_holidays(day.year)


def next_business_day(day: date) -> date:
    """``day`` itself when it is a business day, else the next one."""
    while not is_business_day(day):
        day += timedelta(days=1)
    return day


def add_business_days(day: date, days: int) -> date:
    """``day`` plus ``days`` business days (``day`` need not be one)."""
    while days > 0:
        day += timedelta(days=1)
        if is_business_day(day):
            days -= 1
    return day


def parse_cutoff(raw: object) -> time | None:
    """``DISPATCH_CUTOFF`` (``HH:MM``) as a time; empty means no cutoff."""

    if not raw:
        return None
    # ``time.fromisoformat`` alone is too lenient ("24:00" reads as
    # midnight, "1500" as 15:00); the admin validator is the one rule.
    if not validate_dispatch_cutoff_setting(raw):
        raise ValueError(f"not HH:MM: {raw!r}")
    return time.fromisoformat(str(raw))


def dispatch_date(placed_at: datetime, cutoff: time | None) -> date:
    local = timezone.localtime(placed_at)
    day = local.date()
    if cutoff is not None and local.time() >= cutoff:
        day += timedelta(days=1)
    return next_business_day(day)


def dispatch_day_ends(day: date, cutoff: time | None) -> datetime:
    """The first moment whose dispatch day is later than ``day``, a
    dispatch day :func:`dispatch_date` returned.

    Every moment from the one that gave ``day`` up to this one gives
    ``day`` too: the days before it that are not business days roll
    forward to it, and so does the evening after the cutoff of the
    business day before it. It ends at ``day``'s cutoff, or, with no
    cutoff, at the midnight that ends ``day``.

    ``day`` is a business day, a weekday, and the store's clock
    (``settings.TIME_ZONE``, Europe/Athens) changes only on Sundays, at
    03:00 and 04:00, so neither moment falls in a skipped or repeated
    hour.
    """
    if cutoff is None:
        return timezone.make_aware(
            datetime.combine(day + timedelta(days=1), time.min)
        )
    return timezone.make_aware(datetime.combine(day, cutoff))


def estimated_delivery(
    rate: ShippingRate | None,
    placed_at: datetime,
    cutoff: time | None,
) -> DeliveryEstimate | None:
    """The estimate for a parcel sent at ``placed_at``, or ``None`` when
    the rate has no estimate. No default is invented for a rate that
    does not state one."""
    if rate is None or rate.delivery_days_max is None:
        return None
    day = dispatch_date(placed_at, cutoff)
    return DeliveryEstimate(
        date=add_business_days(day, rate.delivery_days_max),
        valid_until=dispatch_day_ends(day, cutoff),
    )


def store_estimated_delivery(
    rate: ShippingRate | None, placed_at: datetime
) -> DeliveryEstimate | None:
    """:func:`estimated_delivery` with the store's ``DISPATCH_CUTOFF``.

    An estimate is advisory, so an unreadable stored cutoff
    (:func:`configured_cutoff`) gives ``None`` and is logged: no date is
    better than one computed from an invented cutoff, and it must not
    lose what the estimate is shown with (an order being created, a
    product page's shipping price). The cutoff is read only for a rate
    that states its days.
    """
    if rate is None or rate.delivery_days_max is None:
        return None
    try:
        cutoff = configured_cutoff()
    except ValueError:
        logger.exception("Estimated delivery skipped")
        return None
    return estimated_delivery(rate, placed_at, cutoff)


def configured_cutoff() -> time | None:
    """The stored cutoff; ``None`` means the setting is empty.

    Raises ``ValueError`` naming the setting and its raw value when it
    is not ``HH:MM``. Admin and API saves are validated, but the ORM,
    seeders and migrations write it unchecked; the caller
    (:func:`store_estimated_delivery`) decides what an unreadable value
    means (``None`` here would wrongly read as "no cutoff, ships
    today").
    """

    raw = store_setting("DISPATCH_CUTOFF")
    try:
        return parse_cutoff(raw)
    except ValueError as exc:
        raise ValueError(
            f"DISPATCH_CUTOFF setting is not HH:MM: {raw!r}"
        ) from exc
