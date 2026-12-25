"""``core.utils.dates.last_day`` and its filter: an end, named as a day."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings
from django.utils import timezone as django_timezone

from core.utils.dates import last_day
from emails.recipients import Recipient
from emails.registry import registry
from emails.render import render
from emails.types import RenderEnv

ATHENS = ZoneInfo("Europe/Athens")


@pytest.mark.parametrize(
    ("end", "day"),
    [
        # 1 January 00:00 in the shop.
        ("2026-12-31T22:00:00Z", date(2026, 12, 31)),
        ("2026-12-31T22:00:01Z", date(2027, 1, 1)),
        ("2026-12-31T21:59:59Z", date(2026, 12, 31)),
        # Clocks go forward on 28 March 2027 at 03:00, and back on 31 October
        # at 04:00: the midnight before each change, and the one after it.
        ("2027-03-27T22:00:00Z", date(2027, 3, 27)),
        ("2027-03-28T21:00:00Z", date(2027, 3, 28)),
        ("2027-03-28T22:00:00Z", date(2027, 3, 29)),
        ("2027-10-30T21:00:00Z", date(2027, 10, 30)),
        ("2027-10-31T22:00:00Z", date(2027, 10, 31)),
        ("2027-10-31T21:00:00Z", date(2027, 10, 31)),
    ],
)
def test_the_last_day_is_the_shops_and_a_midnight_belongs_to_the_day_before(
    end, day
):
    moment = datetime.fromisoformat(end)

    assert last_day(moment) == day
    # However the moment is written, and wherever the reader's clock is set.
    assert last_day(moment.astimezone(ATHENS)) == day
    assert last_day(moment.astimezone(timezone(timedelta(hours=-8)))) == day
    with django_timezone.override(ZoneInfo("America/New_York")):
        assert last_day(moment) == day


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key", ["giftcard.delivery", "giftcard.expiry_reminder"]
)
@pytest.mark.parametrize(
    ("end", "said"),
    [
        (datetime(2026, 12, 31, 22, tzinfo=UTC), "31/12/2026"),
        (datetime(2027, 3, 28, 21, tzinfo=UTC), "28/03/2027"),
        (datetime(2027, 10, 31, 22, tzinfo=UTC), "31/10/2027"),
        (datetime(2027, 1, 1, 10, tzinfo=UTC), "01/01/2027"),
    ],
)
def test_a_gift_cards_mails_name_its_last_day(key, end, said):
    email_type = registry.get(key)
    env = RenderEnv(
        language="el", recipient=Recipient("ada@example.test", "el")
    )
    card = email_type.sample(env)
    card.expires_at = end

    rendered = render(email_type, card, env)

    for body in (rendered.html, rendered.text):
        assert re.findall(r"\d\d/\d\d/20\d\d", body) == [said]


#: The end of something, printed as a day without ``last_day``. Django reads
#: spaces around a filter's bar and either kind of quotes.
BARE_END = re.compile(
    r"\b(?:expires?_at|ends?_at|valid_until)\s*\|\s*date:"
    r"""(["'])(?:SHORT_)?DATE_FORMAT\1"""
)


@pytest.mark.parametrize(
    ("printed", "is_bare"),
    [
        ('{{ card.expires_at|date:"SHORT_DATE_FORMAT" }}', True),
        ("{{ card.expires_at | date:'SHORT_DATE_FORMAT' }}", True),
        ('{% blocktrans with d=offer.ends_at|date:"DATE_FORMAT" %}', True),
        ('{{ card.expires_at|last_day|date:"SHORT_DATE_FORMAT" }}', False),
        ("{{ card.expires_at | last_day | date:'DATE_FORMAT' }}", False),
        # With its hour: the moment itself.
        ('{{ expires_at|date:"SHORT_DATETIME_FORMAT" }}', False),
    ],
)
def test_what_counts_as_an_end_printed_by_itself(printed, is_bare):
    assert bool(BARE_END.search(printed)) is is_bare


def test_no_template_names_the_day_of_an_end_by_itself():
    """An end shown as a day goes through ``last_day``."""
    found = [
        str(path.relative_to(settings.SRC_DIR))
        for suffix in ("html", "txt")
        for path in sorted(Path(settings.SRC_DIR).rglob(f"*.{suffix}"))
        if BARE_END.search(path.read_text(encoding="utf-8"))
    ]

    assert found == []
