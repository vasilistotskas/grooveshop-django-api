"""One run of the sender after another, against a stand-in for the mail
provider that keeps what it was sent and answers as it is told to."""

from __future__ import annotations

import smtplib
from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import DatabaseError
from django.utils import timezone, translation
from extra_settings.models import Setting

from admin.dashboard.store.alerts import StoreAlerts
from emails.models import EmailLog
from newsletter import daily, delivery, sending
from newsletter.emails import PAUSE_ADVICE
from newsletter.models import (
    CampaignRecipient,
    NewsletterCampaign,
    PauseReason,
)
from newsletter.tasks import queue_due_campaigns, tell_campaign_paused
from tenant.enum import TenantMembershipRole
from tests.integration.newsletter.conftest import (
    campaign_of,
    outcomes,
    started,
    subscriber,
)
from tests.integration.newsletter.provider import (
    ADA,
    ALREADY,
    BOB,
    CY,
    finish,
    run,
    state,
)
from tests.utils.staff import store_staff
from tests.utils.store_settings import set_store_setting_int
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db


def test_250_recipients_are_three_requests_and_each_gets_one(
    topic, sender, resend, clock
):
    addresses = [f"reader-{number}@example.test" for number in range(250)]
    for address in addresses:
        subscriber(topic, address)
    campaign = started(topic, sender)

    finish(campaign, clock)

    assert [len(to) for to in resend.recipients()] == [100, 100, 50]
    assert resend.mailed == Counter(addresses)
    assert state(campaign) == ("SENT", "")
    assert [key for key, _messages in resend.requests] == [
        f"newsletter/{campaign.uuid}/{number}" for number in (1, 2, 3)
    ]


def test_each_mail_carries_its_own_unsubscribe_and_its_log_row(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    run(campaign)

    [(key, messages)] = resend.requests
    links = [each["headers"]["List-Unsubscribe"] for each in messages]
    assert len(set(links)) == 3
    assert {each["from"] for each in messages} == {
        "Acme Gadgets <news@acme.example>"
    }
    for number, (message, recipient) in enumerate(
        zip(messages, campaign.recipients.order_by("pk"), strict=True)
    ):
        assert message["tags"] == [
            {"name": "schema", "value": "acme"},
            {"name": "log", "value": str(recipient.uuid)},
        ]
        log = EmailLog.objects.get(uuid=recipient.uuid)
        assert (log.status, log.provider_message_id) == (
            "sent",
            f"{key}-{number}",
        )


def test_a_newsletter_has_its_own_sender_when_the_store_names_one(
    topic, sender, resend, store, three
):
    store.newsletter_from_email = "letters@acme.example"
    store.save()

    run(started(topic, sender))

    [(_key, messages)] = resend.requests
    assert {each["from"] for each in messages} == {
        "Acme Gadgets <letters@acme.example>"
    }


def test_each_run_queues_the_next(topic, sender, resend, three, queued):
    set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 100)
    with patch("emails.resend.MAX_BATCH", 2):
        campaign = started(topic, sender)
        # What the worker does, run after run.
        for args, _delay in queued:
            delivery.run(*args)

    assert queued == [
        ([campaign.pk, 1], 0),
        ([campaign.pk, 2], 2),
        ([campaign.pk, 3], 2),
    ]
    assert resend.mailed == Counter([ADA, BOB, CY])
    assert state(campaign) == ("SENT", "")


def test_a_run_for_tomorrow_waits_for_the_sweep(
    topic, sender, resend, three, queued
):
    campaign = started(topic, sender)
    resend.script = [(429, "daily_quota_exceeded")]
    run(campaign)

    assert queued == [([campaign.pk, 1], 0)]


def test_the_same_run_twice_is_one_batch(topic, sender, resend, three):
    campaign = started(topic, sender)

    assert delivery.run(campaign.pk, 1) == "batch sent"
    assert delivery.run(campaign.pk, 1) == "stale"

    assert len(resend.requests) == 1


def test_no_request_leaves_without_its_log_rows(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    with (
        patch.object(EmailLog, "save", side_effect=DatabaseError),
        pytest.raises(DatabaseError),
    ):
        run(campaign)
    assert resend.requests == []

    assert run(campaign) == "batch sent"

    assert resend.mailed == {ADA: 1, BOB: 1, CY: 1}


def test_a_store_that_no_longer_names_itself_is_paused(
    topic, sender, resend, three
):
    campaign = started(topic, sender)
    vat_id = Setting.objects.filter(name="INVOICE_SELLER_VAT_ID")
    vat_id.update(value_string="")

    assert run(campaign) == "paused: LEGAL_DETAILS"
    with pytest.raises(sending.SendRefused):
        sending.resume(campaign.pk)
    assert resend.requests == []

    vat_id.update(value_string="123456789")
    sending.resume(campaign.pk)
    assert run(campaign) == "batch sent"


def test_only_the_invalid_message_fails(topic, sender, resend, three, clock):
    campaign = started(topic, sender)
    resend.invalid = {BOB}

    finish(campaign, clock)

    assert resend.recipients() == [[ADA, BOB, CY], [ADA], [BOB], [CY]]
    assert len({key for key, _messages in resend.requests}) == 4
    assert outcomes(campaign) == {ADA: "SENT", BOB: "FAILED", CY: "SENT"}
    assert EmailLog.objects.get(recipient_masked__startswith="b").status == (
        "failed"
    )


def test_ten_refused_messages_stop_the_campaign(topic, sender, resend, clock):
    for number in range(12):
        subscriber(topic, f"reader-{number}@example.test")
    campaign = started(topic, sender)
    resend.invalid = {f"reader-{number}@example.test" for number in range(12)}

    finish(campaign, clock)

    assert state(campaign) == ("PAUSED", "REFUSED")
    assert Counter(outcomes(campaign).values()) == {"FAILED": 10, "PENDING": 2}


@pytest.mark.parametrize(
    ("answer", "did", "waits"),
    [
        ((429, "rate_limit_exceeded"), "provider busy", timedelta(minutes=1)),
        (
            (409, "concurrent_idempotent_requests"),
            "no answer",
            timedelta(minutes=1),
        ),
        (
            # 12:00 in Athens: until 10:00 tomorrow.
            (429, "daily_quota_exceeded"),
            "provider's day used up",
            timedelta(hours=22),
        ),
    ],
)
def test_an_answer_that_asks_to_wait(
    topic, sender, resend, three, clock, answer, did, waits
):
    campaign = started(topic, sender)
    resend.script = [answer]

    assert run(campaign) == did

    campaign.refresh_from_db()
    assert campaign.next_batch_at == clock.now + waits
    assert resend.mailed == {}
    finish(campaign, clock)
    assert resend.mailed == Counter([ADA, BOB, CY])


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((429, "monthly_quota_exceeded"), "MONTHLY_QUOTA"),
        ((401, "restricted_api_key"), "SENDER_REFUSED"),
        ((403, "validation_error"), "SENDER_REFUSED"),
    ],
)
def test_an_answer_that_stops_the_campaign(
    topic, sender, resend, three, clock, answer, reason
):
    campaign = started(topic, sender)
    resend.script = [answer]

    run(campaign)

    assert state(campaign) == ("PAUSED", reason)
    # A month later the batch still goes out: it is known not to have.
    clock.now += timedelta(days=30)
    sending.resume(campaign.pk)
    finish(campaign, clock)
    assert resend.mailed == Counter([ADA, BOB, CY])


def test_a_store_that_lost_its_key_is_paused(
    topic, sender, resend, store, three
):
    campaign = started(topic, sender)
    store.resend_api_key = ""
    store.save()

    # The notice cannot leave either: the dashboard says it.
    with patch("newsletter.tasks.tell_campaign_paused.apply_async"):
        run(campaign)

    assert state(campaign) == ("PAUSED", "SENDER_REFUSED")
    assert resend.requests == []


def test_a_mail_that_cannot_be_built_stops_before_any_request(
    topic, sender, resend, three
):
    campaign = started(topic, sender)
    with patch("newsletter.delivery.build_message", side_effect=KeyError("x")):
        run(campaign)

    assert state(campaign) == ("PAUSED", "CANNOT_BUILD")
    assert resend.requests == []


def test_an_unsubscribe_while_the_mails_are_built_is_honoured(
    topic, sender, resend, three
):
    campaign = started(topic, sender)
    build = delivery.build_message

    def slow(email_type, obj, recipient):
        if recipient.address == CY:
            three[0].unsubscribe()
        return build(email_type, obj, recipient)

    with patch("newsletter.delivery.build_message", side_effect=slow):
        run(campaign)

    assert resend.recipients() == [[BOB, CY]]


@pytest.mark.parametrize("press", [sending.pause, sending.cancel])
def test_a_stop_while_the_mails_are_built_sends_nothing(
    topic, sender, resend, three, press
):
    campaign = started(topic, sender)
    build = delivery.build_message

    def slow(*args):
        if state(campaign)[0] == "SENDING":
            press(campaign.pk)
        return build(*args)

    with patch("newsletter.delivery.build_message", side_effect=slow):
        assert run(campaign) == "stopped meanwhile"

    assert resend.requests == []


def test_cancel_during_a_request_keeps_its_answer(topic, sender, resend, three):
    set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 2)
    campaign = started(topic, sender)
    resend.during = lambda: sending.cancel(campaign.pk)

    run(campaign)
    assert run(campaign) == "closed"

    assert outcomes(campaign) == {
        ADA: "SENT",
        BOB: "SENT",
        CY: "SKIPPED:CANCELLED",
    }
    assert len(resend.requests) == 1


def test_a_suspended_store_sends_nothing_and_does_not_go_on_by_itself(
    topic, sender, resend, store, three
):
    campaign = started(topic, sender)
    store.suspended_at = timezone.now()
    store.save()

    run(campaign)

    assert state(campaign) == ("PAUSED", "STORE_SUSPENDED")
    assert resend.requests == []


def test_an_account_that_moved_is_mailed_and_logged_at_the_new_address(
    topic, sender, resend, clock
):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    campaign = started(topic, sender)
    resend.script = [(429, "rate_limit_exceeded")]
    run(campaign)
    account.email = BOB
    account.save()

    finish(campaign, clock)

    assert resend.mailed == Counter([BOB])
    recipient = CampaignRecipient.objects.get()
    log = EmailLog.objects.get()
    assert (log.uuid, log.recipient_hash, log.recipient_masked) == (
        recipient.uuid,
        recipient.address_hash,
        "b***@e***.test",
    )


class TestDailyLimit:
    @pytest.fixture(autouse=True)
    def _five(self, topic, resend):
        set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 2)
        for number in range(5):
            subscriber(topic, f"reader-{number}@example.test")

    def test_a_campaign_goes_on_each_day_at_ten(
        self, topic, sender, resend, clock
    ):
        sent = []
        resend.during = lambda: sent.append(
            timezone.localtime(clock.now).strftime("%d %H:%M")
        )

        finish(started(topic, sender), clock)

        assert [len(to) for to in resend.recipients()] == [2, 2, 1]
        assert sent == ["14 12:00", "15 10:00", "16 10:00"]

    @pytest.mark.parametrize(
        ("starts", "sent_first"),
        [
            # The store's midnight has passed and UTC's has not.
            (datetime(2026, 3, 13, 22, 30, tzinfo=UTC), "14 00:30"),
            # Both have, and it is not ten yet.
            (datetime(2026, 3, 14, 2, 19, tzinfo=UTC), "14 04:19"),
            (datetime(2026, 3, 14, 21, 59, tzinfo=UTC), "14 23:59"),
        ],
    )
    def test_the_last_day_promised_is_the_last_day_sent(
        self, topic, sender, resend, clock, starts, sent_first
    ):
        """What went out before ten took that day's room: ten o'clock of the
        same morning has none left."""
        clock.now = starts
        promised = daily.last_batch_at(5, starts)
        sent = []
        resend.during = lambda: sent.append(timezone.localtime(clock.now))
        campaign = started(topic, sender)
        run(campaign)
        assert run(campaign) == "day's limit reached"
        campaign.refresh_from_db()
        waits_until = daily.waits_until(campaign, clock.now)

        finish(campaign, clock)

        assert [at.strftime("%d %H:%M") for at in sent] == [
            sent_first,
            "15 10:00",
            "16 10:00",
        ]
        assert promised == sent[-1]
        assert waits_until == sent[1]

    def test_neither_athens_nor_utcs_day_passes_the_limit(
        self, topic, sender, resend, clock
    ):
        # 23:30 in Athens, 21:30 UTC: two go out.
        clock.now = datetime(2026, 3, 14, 21, 30, tzinfo=UTC)
        campaign = started(topic, sender)
        run(campaign)
        # 00:30 in Athens, a new day there, the same one at Resend.
        clock.now = datetime(2026, 3, 14, 22, 30, tzinfo=UTC)
        campaign.refresh_from_db()

        assert daily.room(clock.now) == 0
        assert run(campaign) == "day's limit reached"

        campaign.refresh_from_db()
        assert timezone.localtime(campaign.next_batch_at).strftime(
            "%d %H:%M"
        ) == ("15 10:00")
        # 02:30 in Athens, a new day at both.
        assert daily.room(datetime(2026, 3, 15, 0, 30, tzinfo=UTC)) == 2

    def test_what_another_campaign_sent_today_counts(
        self, topic, sender, resend, clock
    ):
        first = started(topic, sender)
        run(first)
        sending.cancel(first.pk)
        second = started(topic, sender, name="Second")

        assert run(second) == "day's limit reached"

    def _lost_yesterday(self, topic, sender, resend, clock):
        """A campaign paused with yesterday's batch of two uncertain, and
        what another one sent today."""
        first = started(topic, sender)
        resend.script = [(500, "application_error")]
        assert run(first) == "no answer"
        sending.pause(first.pk)
        clock.now += timedelta(hours=22)
        second = started(topic, sender, name="Second")
        assert run(second) == "batch sent"
        sending.cancel(second.pk)
        sending.resume(first.pk)
        return first

    def test_yesterdays_uncertain_batch_waits_for_room_today(
        self, topic, sender, resend, clock
    ):
        first = self._lost_yesterday(topic, sender, resend, clock)

        assert run(first) == "day's limit reached"

        assert sum(resend.mailed.values()) == 2
        first.refresh_from_db()
        clock.now = first.next_batch_at
        assert run(first) == "outcome unknown"
        assert sum(resend.mailed.values()) == 2

    @pytest.mark.parametrize("settled", ["key used", "cancelled", "paused"])
    def test_a_batch_counts_on_the_day_of_its_last_request(
        self, topic, sender, resend, clock, settled
    ):
        campaign = started(topic, sender)
        resend.script = [(500, "application_error"), "lost", ALREADY]
        assert run(campaign) == "no answer"
        clock.now += timedelta(hours=22)
        assert run(campaign) == "no answer"
        assert sum(resend.mailed.values()) == 2
        clock.now += timedelta(minutes=1)

        if settled == "key used":
            assert run(campaign) == "batch sent"
        else:
            if settled == "cancelled":
                sending.cancel(campaign.pk)
                assert run(campaign) == "closed"
            else:
                sending.pause(campaign.pk)
            campaign = started(topic, sender, name="Second")

        assert run(campaign) == "day's limit reached"
        assert sum(resend.mailed.values()) == 2

    def test_todays_uncertain_batch_is_repeated_within_the_limit(
        self, topic, sender, resend, clock
    ):
        campaign = started(topic, sender)
        resend.script = [(500, "application_error")]
        assert run(campaign) == "no answer"
        clock.now += timedelta(minutes=1)

        assert run(campaign) == "batch sent"

    @pytest.mark.parametrize(
        ("limit", "count", "days"),
        [(0, 500, 1), (2, 2, 1), (2, 3, 2), (2, 5, 3)],
    )
    def test_how_many_days_the_page_promises(self, clock, limit, count, days):
        set_store_setting_int("NEWSLETTER_DAILY_LIMIT", limit)

        assert daily.days_for(count, clock.now) == days

    def test_a_day_already_used_up_is_not_promised(
        self, topic, sender, resend, clock
    ):
        run(started(topic, sender))

        assert daily.days_for(5, clock.now) == 3


class TestSweep:
    def _queued(self) -> list[tuple]:
        with patch("newsletter.tasks.send_campaign_batch.delay") as delay:
            queue_due_campaigns()
        return [call.args for call in delay.call_args_list]

    def test_it_queues_what_nothing_else_started(
        self, topic, sender, resend, three, clock
    ):
        campaign = started(topic, sender)
        assert self._queued() == []

        clock.now += timedelta(minutes=1)

        assert self._queued() == [(campaign.pk, 1)]

    def test_it_leaves_a_paused_and_a_waiting_campaign(
        self, topic, sender, resend, three, clock
    ):
        campaign = started(topic, sender)
        resend.script = [(429, "daily_quota_exceeded")]
        run(campaign)
        clock.now += timedelta(hours=1)
        assert self._queued() == []

        sending.pause(campaign.pk)
        clock.now += timedelta(days=2)
        assert self._queued() == []

    def test_it_closes_a_cancelled_campaign(
        self, topic, sender, resend, three, clock
    ):
        campaign = started(topic, sender)
        sending.cancel(campaign.pk)
        clock.now += timedelta(minutes=1)
        assert self._queued() == [(campaign.pk, 2)]

        assert run(campaign) == "closed"
        assert self._queued() == []


class TestOverSmtp:
    """Staging: one message for each request, and no idempotency key."""

    def test_each_gets_one_mail(self, topic, sender, three, clock):
        campaign = started(topic, sender)

        finish(campaign, clock)

        assert [message.to for message in mail.outbox] == [[ADA], [BOB], [CY]]
        assert set(outcomes(campaign).values()) == {"SENT"}

    @pytest.mark.parametrize(
        ("error", "outcome"),
        [
            (smtplib.SMTPServerDisconnected("gone"), "UNKNOWN"),
            (smtplib.SMTPRecipientsRefused({ADA: (550, b"")}), "FAILED"),
            (smtplib.SMTPRecipientsRefused({ADA: (451, b"")}), "PENDING"),
            (ConnectionRefusedError(), "PENDING"),
        ],
    )
    def test_an_answer_that_is_no_yes(
        self, topic, sender, three, clock, error, outcome
    ):
        campaign = started(topic, sender)
        with patch(
            "emails.transport.EmailMultiAlternatives.send", side_effect=error
        ):
            run(campaign)

        assert outcomes(campaign)[ADA] == outcome

    def test_a_worker_that_died_with_a_mail_in_hand(
        self, topic, sender, three, clock
    ):
        campaign = started(topic, sender)
        with (
            patch(
                "emails.transport.EmailMultiAlternatives.send",
                side_effect=SystemExit,
            ),
            pytest.raises(SystemExit),
        ):
            run(campaign)

        finish(campaign, clock)

        assert outcomes(campaign) == {ADA: "UNKNOWN", BOB: "SENT", CY: "SENT"}


def test_the_store_is_told_why_it_stopped(topic, sender, resend, three, clock):
    campaign = started(topic, sender)
    resend.script = [(429, "monthly_quota_exceeded")]
    with patch("newsletter.tasks.tell_campaign_paused.apply_async") as told:
        run(campaign)
    campaign.refresh_from_db()
    notice = told.call_args.kwargs["args"]
    assert notice == [campaign.pk, campaign.step]

    with patch("newsletter.tasks.email_send.send_email") as send:
        send.return_value = []
        tell_campaign_paused(*notice)
        [(key, about)] = [call.args for call in send.call_args_list]
        assert (key, about.pk) == ("team.campaign_paused", campaign.pk)

        sending.resume(campaign.pk)
        assert tell_campaign_paused(*notice) == "no longer paused"
        # Paused again, by the team: that is not what the notice is about.
        sending.pause(campaign.pk)
        assert tell_campaign_paused(*notice) == "no longer paused"
        assert send.call_count == 1


def test_the_notice_reaches_the_stores_inbox(
    topic, sender, resend, three, store
):
    campaign = started(topic, sender)
    sending.pause_for(campaign.pk, "BOUNCES")

    [message] = resend.alone
    assert message["to"] == ["owner@store.test"]
    assert "Spring offers" in message["subject"]


@pytest.mark.parametrize(
    ("role", "reason", "shown"),
    [
        (TenantMembershipRole.OWNER, "SENDER_REFUSED", 1),
        (TenantMembershipRole.OWNER, "STAFF", 0),
        (TenantMembershipRole.STAFF, "BOUNCES", 0),
    ],
)
def test_the_dashboard_says_what_paused_it(
    topic, sender, resend, three, store, rf, role, reason, shown
):
    campaign = started(topic, sender)
    if reason == "STAFF":
        sending.pause(campaign.pk)
    else:
        sending.pause_for(campaign.pk, reason)
    request = rf.get("/")
    request.user = store_staff(store, role)

    alerts = StoreAlerts(request=request).get_context_data()["alerts"]

    assert (
        len([each for each in alerts if "Spring offers" in str(each["title"])])
        == shown
    )


def test_a_refused_text_is_corrected_in_a_copy():
    # A campaign that left the draft is read-only (``NewsletterCampaignAdmin``).
    with translation.override("en"):
        advice = str(PAUSE_ADVICE[PauseReason.REFUSED])

    assert "press Cancel, then Duplicate, and correct the copy" in advice


def test_your_own_pause_tells_nobody(topic, sender, three):
    campaign = started(topic, sender)
    with patch("newsletter.tasks.tell_campaign_paused.apply_async") as told:
        sending.pause(campaign.pk)

    told.assert_not_called()


def test_a_draft_is_never_sent(topic, sender, resend, three):
    campaign = campaign_of(topic)

    assert delivery.run(campaign.pk, 0) == "not sending"
    assert NewsletterCampaign.objects.get().status == "DRAFT"
    assert resend.requests == []
