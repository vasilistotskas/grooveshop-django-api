"""When a guest's notice of consent and their reminders leave, by a clock
(django#1215).

The run starts on the hour, a guest leaves at any second of it, and a send
takes seconds. So the times the docs and the setting name are measured here,
not in time moved by hand, which hides what falls between two runs. The same
clock says for how long an email that told an address counts for a new tick.
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from cart.models import Cart, CheckoutVisit
from cart.reminder_switch import NOTICE_EMAIL
from emails import transport
from emails.models import EmailLog
from emails.status import Status
from order.factories.order import OrderFactory
from order.tasks.periodic import send_checkout_abandonment_emails
from tests.utils.checkout_reminders import (
    ADDRESS,
    assert_only_the_tick_is_kept,
    left_checkout,
    set_reminder_hours,
    tick,
    untick,
)

pytestmark = pytest.mark.django_db

NOTICE = "notice"
REMINDER = "reminder"
A_SEND_TAKES = timedelta(seconds=40)
#: Minutes past the hour at which a guest leaves: the ends of the hour, and
#: both sides of the half hour the notice waits.
MINUTES = [0, 0.02, 15, 29.98, 30, 30.02, 45, 59.98]


class Clock:
    """The time, which only this moves."""

    def __init__(self) -> None:
        self.started = datetime.now(tz=timezone.get_current_timezone()).replace(
            minute=0, second=0, microsecond=0
        )
        self.now = self.started

    def __call__(self) -> datetime:
        return self.now

    def at(self, *, hours: float) -> None:
        self.now = self.started + timedelta(hours=hours)


@pytest.fixture(autouse=True)
def clock() -> Generator[Clock]:
    clock = Clock()
    deliver = transport.deliver

    def slowly(*args, **kwargs):
        clock.now += A_SEND_TAKES
        return deliver(*args, **kwargs)

    with (
        patch("django.utils.timezone.now", clock),
        patch("emails.transport.deliver", side_effect=slowly),
    ):
        yield clock


@pytest.fixture
def cart():
    return Cart.objects.create()


def run() -> list[str]:
    """One run: what left, by kind."""
    before = len(mail.outbox)
    send_checkout_abandonment_emails.run()
    return [
        NOTICE if "this consent was given" in each.body else REMINDER
        for each in mail.outbox[before:]
    ]


def leave(cart: Cart) -> None:
    """The guest ticks the box and leaves, now."""
    assert tick(cart).status_code == 204
    left_checkout(cart, hours_ago=0)


def hours_until_each(clock: Clock, *, until: int) -> list[tuple[str, float]]:
    """The hourly runs after the guest left: what leaves, and how many hours
    after the guest did its run starts."""
    left_at = clock.now
    first = int((left_at - clock.started) / timedelta(hours=1)) + 1
    seen = []
    for hour in range(first, first + until):
        clock.at(hours=hour)
        after = (clock.now - left_at) / timedelta(hours=1)
        seen += [(kind, after) for kind in run()]
    return seen


class TestTheHoursTheTextsName:
    @pytest.mark.parametrize("minute", MINUTES)
    @pytest.mark.parametrize(
        ("steps", "between"),
        [
            ([1, 14], [(12.5, 13.5), (14, 15)]),
            ([1, 24], [(12.5, 13.5), (24, 25)]),
            ([1, 3, 6], [(12.5, 13.5)]),
        ],
        ids=str,
    )
    def test_whenever_the_guest_leaves(
        self, cart, clock, steps, between, minute
    ):
        set_reminder_hours(*steps)
        clock.at(hours=minute / 60)
        leave(cart)

        [(first, notice_after), *reminders] = hours_until_each(clock, until=30)

        assert first == NOTICE
        assert 0.5 <= notice_after < 1.5
        assert [kind for kind, _after in reminders] == [REMINDER] * len(between)
        for (_kind, after), (earliest, latest) in zip(
            reminders, between, strict=True
        ):
            assert earliest <= after <= latest

    @pytest.mark.parametrize("late", [-20, 20], ids=["earlier", "later"])
    def test_a_run_that_starts_seconds_off_makes_no_hour_more(
        self, cart, clock, late
    ):
        """The queue decides the second at which a run starts."""
        set_reminder_hours(1, 24)
        leave(cart)
        clock.at(hours=1)
        started = clock.now
        assert run() == [NOTICE]
        assert CheckoutVisit.objects.get().informed_at == started

        clock.at(hours=12)
        assert run() == []
        clock.at(hours=13 + late / 3600)
        assert run() == [REMINDER]

    def test_a_late_notice_is_followed_by_the_reminder_it_counts(
        self, cart, clock
    ):
        """The last run that may still send it leaves the reminder one run."""
        set_reminder_hours(1)
        clock.at(hours=0.1)
        leave(cart)
        clock.at(hours=13)
        assert run() == [NOTICE]

        clock.at(hours=25)
        assert run() == [REMINDER]


class TestANoticeCountsForANewTick:
    """A guest who comes back finds an empty address, so the storefront takes
    the first consent back and asks for a new tick."""

    @pytest.fixture(autouse=True)
    def told(self, clock, cart):
        set_reminder_hours(1, 24)
        leave(cart)
        clock.at(hours=1)
        assert run() == [NOTICE]

    def test_the_same_address_is_not_told_again(self, cart, clock):
        told_at = EmailLog.objects.get(type_key=NOTICE_EMAIL).sent_at
        for hour in (2, 4, 6, 8):
            clock.at(hours=hour)
            untick(cart)
            assert not CheckoutVisit.objects.exists()
            leave(cart)
            clock.at(hours=hour + 1)
            assert run() == []
            visit = CheckoutVisit.objects.get()
            assert (visit.informed_at, visit.told_hours) == (told_at, [1, 24])

        clock.at(hours=12)
        assert run() == []
        clock.at(hours=13)
        assert run() == [REMINDER]
        clock.at(hours=32)
        assert run() == [REMINDER]
        assert_only_the_tick_is_kept(cart)

    @pytest.mark.parametrize(
        ("days", "left"), [(6.9, []), (7.1, [NOTICE])], ids=["within", "after"]
    )
    def test_for_a_week(self, cart, clock, days, left):
        untick(cart)
        clock.at(hours=days * 24)
        leave(cart)
        clock.at(hours=days * 24 + 1)

        assert run() == left

    @pytest.mark.parametrize(
        "steps", [[1, 24, 48], [1, 48], [1]], ids=["more", "later", "fewer"]
    )
    def test_not_when_it_promised_other_steps(self, cart, clock, steps):
        untick(cart)
        set_reminder_hours(*steps)
        leave(cart)
        clock.at(hours=2)

        assert run() == [NOTICE]
        assert CheckoutVisit.objects.get().told_hours == steps

    def test_not_after_an_order(self, cart, clock):
        """Its reminders belong to what was ordered."""
        clock.at(hours=2)
        OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        mail.outbox.clear()
        clock.at(hours=3)
        untick(cart)
        leave(cart)
        clock.at(hours=4)

        assert run() == [NOTICE]

    @pytest.mark.parametrize("status", [Status.BOUNCED, Status.DELAYED])
    def test_not_when_it_did_not_arrive(self, cart, clock, status):
        EmailLog.objects.update(status=status)
        untick(cart)
        leave(cart)
        clock.at(hours=2)

        assert run() == [NOTICE]

    def test_nor_for_the_reminders_of_two_carts(self, cart, clock):
        """It counted one series: one that began on another cart since ends
        this one, though the address ordered in between."""
        other = Cart.objects.create()
        clock.at(hours=2)
        leave(other)
        clock.at(hours=3)
        assert run() == []
        clock.at(hours=12.5)
        left_checkout(other, hours_ago=0)
        clock.at(hours=13)
        assert run() == [REMINDER]
        clock.at(hours=13.2)
        OrderFactory(num_order_items=0, user=None, email=ADDRESS)
        mail.outbox.clear()
        clock.at(hours=13.3)
        left_checkout(other, hours_ago=0)
        clock.at(hours=15)

        assert run() == []
        assert_only_the_tick_is_kept(other)
