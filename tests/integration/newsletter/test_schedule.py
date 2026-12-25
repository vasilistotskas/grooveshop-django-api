"""A campaign that starts by itself: when, once, and what happens when it
cannot."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.forms import ValidationError
from django.test import RequestFactory

from admin.dashboard.store.alerts import StoreAlerts
from emails.models import EmailSwitch
from emails.send import send_email
from newsletter import sending
from newsletter.admin import ScheduleForm
from newsletter.emails import NOT_STARTED_ADVICE, NOT_STARTED_KEY
from newsletter.models import (
    CampaignRecipient,
    NewsletterCampaign,
    NotStartedReason,
)
from newsletter.sending import Refusal, SendRefused
from newsletter.tasks import queue_due_campaigns, tell_campaign_not_started
from tests.integration.newsletter.conftest import (
    campaign_of,
    started,
    subscriber,
)
from tests.integration.newsletter.provider import run
from tests.utils.store_settings import set_store_setting_int

pytestmark = pytest.mark.django_db

ADA, BOB = "ada@example.test", "bob@example.test"
#: Noon in Athens (``clock``) is 10:00 UTC; the campaign is for 18:00.
AT = datetime(2026, 3, 14, 16, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _ready(sender, clock):
    """The store may send, and the time stands still."""


@pytest.fixture
def readers(topic):
    return [subscriber(topic, ADA), subscriber(topic, BOB, language="en")]


@pytest.fixture
def scheduled(topic, sender, readers):
    campaign = campaign_of(topic)
    return sending.schedule(
        campaign.pk, staff=sender, seen=campaign.updated_at, when=AT
    )


def _refused(call, *args, **kwargs) -> Refusal:
    with pytest.raises(SendRefused) as refused:
        call(*args, **kwargs)
    return refused.value.refusal


def _state(campaign) -> tuple[str, str]:
    campaign.refresh_from_db()
    return campaign.status, campaign.not_started_reason


@pytest.fixture(autouse=True)
def told():
    """The campaigns whose store is to be told that they did not start."""
    campaigns: list[int] = []
    with patch(
        "newsletter.tasks.tell_campaign_not_started.apply_async",
        side_effect=lambda *, args, **options: campaigns.extend(args),
    ):
        yield campaigns


class TestSchedule:
    def test_it_writes_nobody_down_yet(self, scheduled, sender):
        assert _state(scheduled) == ("SCHEDULED", "")
        assert scheduled.scheduled_for == AT
        assert scheduled.sent_by_id == sender.pk
        assert scheduled.started_at is None
        assert not CampaignRecipient.objects.exists()

    @pytest.mark.parametrize(
        ("ahead", "refused"),
        [
            (timedelta(minutes=-1), True),
            (timedelta(minutes=4, seconds=59), True),
            (timedelta(minutes=5), False),
        ],
    )
    def test_the_time_is_at_least_five_minutes_ahead(
        self, topic, sender, readers, clock, ahead, refused
    ):
        campaign = campaign_of(topic)
        asked = {
            "staff": sender,
            "seen": campaign.updated_at,
            "when": clock.now + ahead,
        }
        if refused:
            assert (
                _refused(sending.schedule, campaign.pk, **asked)
                == Refusal.TOO_SOON
            )
            assert _state(campaign) == ("DRAFT", "")
        else:
            sending.schedule(campaign.pk, **asked)
            assert _state(campaign) == ("SCHEDULED", "")

    def test_an_edit_since_the_page_was_shown_refuses_it(
        self, topic, sender, readers
    ):
        campaign = campaign_of(topic)
        seen = campaign.updated_at
        NewsletterCampaign.objects.filter(pk=campaign.pk).update(
            updated_at=seen + timedelta(seconds=1)
        )

        assert (
            _refused(
                sending.schedule,
                campaign.pk,
                staff=sender,
                seen=seen,
                when=AT,
            )
            == Refusal.CHANGED
        )

    def test_what_is_missing_is_said_today(self, topic, sender, readers):
        campaign = campaign_of(topic, languages=("en",))

        assert (
            _refused(
                sending.schedule,
                campaign.pk,
                staff=sender,
                seen=campaign.updated_at,
                when=AT,
            )
            == Refusal.NOT_READY
        )

    def test_another_one_being_sent_does_not_refuse_it(
        self, topic, sender, readers
    ):
        started(topic, sender)
        campaign = campaign_of(topic)

        sending.schedule(
            campaign.pk, staff=sender, seen=campaign.updated_at, when=AT
        )

        assert _state(campaign) == ("SCHEDULED", "")

    def test_back_to_draft_takes_it_off(self, scheduled, clock):
        sending.unschedule(scheduled.pk)
        clock.now = AT

        assert sending.start_scheduled(scheduled.pk) == "not due"
        assert _state(scheduled) == ("DRAFT", "")
        assert scheduled.scheduled_for is None
        assert _refused(sending.unschedule, scheduled.pk) == (
            Refusal.WRONG_STATUS
        )


class TestTheStart:
    def test_not_before_its_time(self, scheduled, clock):
        clock.now = AT - timedelta(seconds=1)

        assert queue_due_campaigns() == 0
        assert sending.start_scheduled(scheduled.pk) == "not due"

    def test_the_sweep_starts_it_with_the_readers_of_that_moment(
        self, topic, scheduled, readers, clock, told
    ):
        readers[0].unsubscribe()
        subscriber(topic, "late@example.test")
        clock.now = AT

        with patch(
            "newsletter.tasks.start_scheduled_campaign.apply_async"
        ) as start:
            assert queue_due_campaigns() == 1
        assert start.call_args.args[0] == (scheduled.pk,)
        assert sending.start_scheduled(scheduled.pk) == "started"

        assert _state(scheduled) == ("SENDING", "")
        assert scheduled.started_at == AT
        assert {
            row.subscription.recipient_email
            for row in scheduled.recipients.select_related("subscription")
        } == {BOB, "late@example.test"}
        assert told == []

    def test_two_starts_send_it_once(self, scheduled, clock, queued):
        """A deploy between the sweep and the task, or two sweeps."""
        clock.now = AT

        assert sending.start_scheduled(scheduled.pk) == "started"
        assert sending.start_scheduled(scheduled.pk) == "not due"

        assert scheduled.recipients.count() == 2
        assert queued == [([scheduled.pk, 1], 0)]

    def test_a_deploy_makes_it_late_not_lost(self, scheduled, clock):
        clock.now = AT + timedelta(hours=1)

        assert sending.start_scheduled(scheduled.pk) == "started"

    def test_longer_than_an_hour_late_it_is_not_sent(
        self, scheduled, clock, told
    ):
        clock.now = AT + timedelta(hours=1, seconds=1)

        sending.start_scheduled(scheduled.pk)

        assert _state(scheduled) == ("DRAFT", "MISSED")
        assert not scheduled.recipients.exists()
        assert told == [scheduled.pk]

    def test_it_waits_an_hour_for_another_one(
        self, topic, sender, scheduled, clock
    ):
        other = started(topic, sender)
        clock.now = AT
        assert (
            sending.start_scheduled(scheduled.pk)
            == "waits for another campaign"
        )
        assert _state(scheduled) == ("SCHEDULED", "")

        clock.now = AT + timedelta(minutes=30)
        sending.pause(other.pk)

        assert sending.start_scheduled(scheduled.pk) == "started"

    def test_after_the_hour_it_is_a_draft_again(
        self, topic, sender, scheduled, clock, told
    ):
        started(topic, sender)
        clock.now = AT + timedelta(hours=1, seconds=1)

        sending.start_scheduled(scheduled.pk)

        assert _state(scheduled) == ("DRAFT", "ANOTHER_SENDING")
        assert told == [scheduled.pk]

    def test_what_fails_at_the_start_is_told(
        self, store, scheduled, clock, told
    ):
        store.from_email_verified = False
        store.save()
        clock.now = AT

        sending.start_scheduled(scheduled.pk)

        assert _state(scheduled) == ("DRAFT", "INCOMPLETE")
        assert scheduled.scheduled_for == AT
        assert scheduled.sent_by_id is None
        assert not scheduled.recipients.exists()
        assert told == [scheduled.pk]

        send_email(NOT_STARTED_KEY, scheduled)

        [message] = mail.outbox
        assert message.to == ["owner@store.test"]
        assert "14/03/2026 6 μμ." in message.body

    def test_a_switched_off_mail_is_named(self, store, scheduled, clock):
        EmailSwitch.objects.create(type_key="newsletter.campaign")
        store.refresh_from_db()  # as the next task reads it
        clock.now = AT

        sending.start_scheduled(scheduled.pk)

        assert _state(scheduled) == ("DRAFT", "SWITCHED_OFF")

    def test_nobody_left_to_read_it(self, scheduled, readers, clock):
        for reader in readers:
            reader.unsubscribe()
        clock.now = AT

        sending.start_scheduled(scheduled.pk)

        assert _state(scheduled) == ("DRAFT", "NO_READERS")

    def test_the_store_is_not_told_of_one_somebody_took_up(
        self, scheduled, sender, clock
    ):
        """The task runs after the campaign was scheduled again."""
        clock.now = AT + timedelta(hours=2)
        sending.start_scheduled(scheduled.pk)
        scheduled.refresh_from_db()
        sending.schedule(
            scheduled.pk,
            staff=sender,
            seen=scheduled.updated_at,
            when=clock.now + timedelta(hours=1),
        )

        assert (
            tell_campaign_not_started(scheduled.pk)
            == "no longer waiting for the store"
        )

    def test_the_daily_limit_holds(self, topic, scheduled, clock, resend):
        """What is left goes on the next morning, as after Send."""
        set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 1)
        clock.now = AT
        sending.start_scheduled(scheduled.pk)

        run(scheduled)
        run(scheduled)

        scheduled.refresh_from_db()
        assert scheduled.status == "SENDING"
        assert sum(resend.mailed.values()) == 1
        assert scheduled.next_batch_at == datetime(
            2026, 3, 15, 8, 0, tzinfo=UTC
        )


class TestTheStoresTime:
    @pytest.mark.parametrize(
        ("typed", "utc"),
        [
            # The clocks go forward on 29 March 2026 and back on 25 October.
            ("2026-03-28T10:00", datetime(2026, 3, 28, 8, 0, tzinfo=UTC)),
            ("2026-03-30T10:00", datetime(2026, 3, 30, 7, 0, tzinfo=UTC)),
            ("2026-10-24T10:00", datetime(2026, 10, 24, 7, 0, tzinfo=UTC)),
            ("2026-10-26T10:00", datetime(2026, 10, 26, 8, 0, tzinfo=UTC)),
        ],
    )
    def test_ten_in_the_morning_is_ten_in_the_store(self, typed, utc):
        form = ScheduleForm({"when": typed})

        assert form.is_valid()
        assert form.cleaned_data["when"] == utc

    @pytest.mark.parametrize("typed", ["2026-03-29T03:30", "2026-10-25T03:30"])
    def test_a_time_that_is_not_one_moment_is_refused(self, typed):
        form = ScheduleForm({"when": typed})

        with pytest.raises(ValidationError) as refused:
            form.fields["when"].clean(typed)
        assert refused.value.code == "ambiguous_timezone"
        assert not form.is_valid()


def test_the_dashboard_says_what_did_not_start(topic, sender):
    """Until somebody edits, sends or schedules it."""
    campaign_of(topic, name="Untouched")
    campaign_of(topic, name="Summer", not_started_reason="MISSED")
    request = RequestFactory().get("/admin/")
    request.user = sender

    alerts = StoreAlerts(request).get_context_data()["alerts"]

    [found] = [each for each in alerts if each["icon"] == "event_busy"]
    advice = str(NOT_STARTED_ADVICE[NotStartedReason.MISSED])
    assert "Summer" in str(found["title"])
    assert advice in str(found)
    assert "?status__exact=DRAFT" in str(found)
