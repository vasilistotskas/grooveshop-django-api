"""One run of the sender after another, against a stand-in for the mail
provider that keeps what it was sent and answers as it is told to."""

from __future__ import annotations

import json
import smtplib
from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import requests
from django.core import mail
from django.db import DatabaseError
from django.utils import timezone, translation
from extra_settings.models import Setting

from admin.dashboard.store.alerts import StoreAlerts
from emails import optout
from emails.events import process
from emails.models import EmailLog, EmailSuppression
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
from tests.utils.staff import store_staff
from tests.utils.store_settings import set_store_setting_int
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

ADA, BOB, CY = (f"{name}@example.test" for name in ("ada", "bob", "cy"))
ALREADY = (409, "invalid_idempotent_request")


class Resend:
    """Resend's batch endpoint: it keeps a key with the first request it
    accepted under it, and an answer can be scripted for each call."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, list[dict]]] = []
        self.alone: list[dict] = []
        self.mailed: Counter[str] = Counter()
        self.keys: dict[str, str] = {}
        self.script: list = []
        self.invalid: set[str] = set()
        self.during = None

    def post(self, url, *, json, headers, timeout):
        if url == "https://api.resend.com/emails":
            self.alone.append(json)  # the store's own mail
            return _answer(200, id="alone")
        assert url == "https://api.resend.com/emails/batch"
        key = headers["Idempotency-Key"]
        self.requests.append((key, json))
        if self.during:
            self.during()
        step = self.script.pop(0) if self.script else None
        if isinstance(step, tuple):
            return _answer(*step)
        to = [message["to"][0] for message in json]
        if self.invalid & set(to):
            return _answer(422, "validation_error")
        body = repr(json)
        if key in self.keys and self.keys[key] != body:
            return _answer(*ALREADY)
        if key not in self.keys:
            self.keys[key] = body
            self.mailed.update(to)
        if step == "lost":
            raise requests.ReadTimeout("no answer")
        return _answer(
            200, data=[{"id": f"{key}-{number}"} for number in range(len(to))]
        )

    def recipients(self) -> list[list[str]]:
        return [
            [message["to"][0] for message in messages]
            for _key, messages in self.requests
        ]


def _answer(status: int, name: str = "", **body) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(
        {"name": name, **body} if name else body
    ).encode()
    return response


@pytest.fixture
def clock():
    """The time, moved by hand: 14 March 2026, 12:00 in Athens."""

    class Clock:
        now = datetime(2026, 3, 14, 10, 0, tzinfo=UTC)

    with (
        patch("django.utils.timezone.now", lambda: Clock.now),
        patch(
            "django.utils.timezone.localdate",
            lambda *args: timezone.localtime(Clock.now).date(),
        ),
    ):
        yield Clock


@pytest.fixture
def resend(settings, store, sender, clock):
    settings.EMAIL_TRANSPORT = "resend"
    store.resend_api_key = "re_store"
    store.save()
    set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 0)
    provider = Resend()
    with patch("emails.resend.requests.post", provider.post):
        yield provider


def _run(campaign) -> str:
    """The run that is due next, at its time."""
    campaign.refresh_from_db()
    return delivery.run(campaign.pk, campaign.step)


def _finish(campaign, clock, *, runs: int = 40) -> list[str]:
    """Every run until the campaign ends or stops, each at its time."""
    did = []
    for _number in range(runs):
        campaign.refresh_from_db()
        if campaign.status != "SENDING":
            return did
        clock.now = max(clock.now, campaign.next_batch_at)
        did.append(delivery.run(campaign.pk, campaign.step))
    raise AssertionError(f"Still being sent after {did}")


def _state(campaign) -> tuple[str, str]:
    campaign.refresh_from_db()
    return campaign.status, campaign.pause_reason


@pytest.fixture
def three(topic):
    return [subscriber(topic, address) for address in (ADA, BOB, CY)]


def test_250_recipients_are_three_requests_and_each_gets_one(
    topic, sender, resend, clock
):
    addresses = [f"reader-{number}@example.test" for number in range(250)]
    for address in addresses:
        subscriber(topic, address)
    campaign = started(topic, sender)

    _finish(campaign, clock)

    assert [len(to) for to in resend.recipients()] == [100, 100, 50]
    assert resend.mailed == Counter(addresses)
    assert _state(campaign) == ("SENT", "")
    assert [key for key, _messages in resend.requests] == [
        f"newsletter/{campaign.uuid}/{number}" for number in (1, 2, 3)
    ]


def test_each_mail_carries_its_own_unsubscribe_and_its_log_row(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    _run(campaign)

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

    _run(started(topic, sender))

    [(_key, messages)] = resend.requests
    assert {each["from"] for each in messages} == {
        "Acme Gadgets <letters@acme.example>"
    }


def test_a_lost_answer_sends_nobody_a_second_mail(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = ["lost"]

    assert _run(campaign) == "no answer"
    assert set(outcomes(campaign).values()) == {"PENDING"}
    # The tokens are signed at another second: another body, the same key.
    clock.now += timedelta(minutes=2)
    _finish(campaign, clock)

    assert len(resend.requests) == 2
    assert resend.requests[0][0] == resend.requests[1][0]
    assert resend.mailed == Counter([ADA, BOB, CY])
    assert outcomes(campaign) == {ADA: "SENT", BOB: "SENT", CY: "SENT"}
    assert set(EmailLog.objects.values_list("status", flat=True)) == {"sent"}


def test_who_unsubscribed_after_a_lost_answer_is_recorded_as_sent(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = ["lost"]
    _run(campaign)
    three[1].unsubscribe()
    clock.now += timedelta(minutes=2)

    _finish(campaign, clock)

    # They did get it: the first request had gone out with them in it.
    assert resend.mailed == Counter([ADA, BOB, CY])
    assert outcomes(campaign) == {ADA: "SENT", BOB: "SENT", CY: "SENT"}
    assert set(EmailLog.objects.values_list("status", flat=True)) == {"sent"}


def test_a_request_that_never_arrived_is_sent(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = [(503, "service_unavailable")]

    assert _run(campaign) == "no answer"
    three[1].unsubscribe()
    _finish(campaign, clock)

    assert resend.mailed == Counter([ADA, CY])
    assert outcomes(campaign) == {
        ADA: "SENT",
        BOB: "SKIPPED:NOT_SUBSCRIBED",
        CY: "SENT",
    }


def test_a_worker_that_dies_after_the_request_costs_nobody_a_second_mail(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    with (
        patch(
            "newsletter.batches.Batch.taken", side_effect=SystemExit("killed")
        ),
        pytest.raises(SystemExit),
    ):
        _run(campaign)

    clock.now += timedelta(minutes=2)
    _finish(campaign, clock)

    assert resend.mailed == Counter([ADA, BOB, CY])
    assert set(outcomes(campaign).values()) == {"SENT"}


def test_a_worker_that_dies_before_the_request_loses_nobody(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    with (
        patch("newsletter.delivery._post", side_effect=SystemExit("killed")),
        pytest.raises(SystemExit),
    ):
        _run(campaign)
    assert resend.requests == []

    _finish(campaign, clock)

    assert resend.mailed == Counter([ADA, BOB, CY])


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
    assert _state(campaign) == ("SENT", "")


def test_a_run_for_tomorrow_waits_for_the_sweep(
    topic, sender, resend, three, queued
):
    campaign = started(topic, sender)
    resend.script = [(429, "daily_quota_exceeded")]
    _run(campaign)

    assert queued == [([campaign.pk, 1], 0)]


def test_the_same_run_twice_is_one_batch(topic, sender, resend, three):
    campaign = started(topic, sender)

    assert delivery.run(campaign.pk, 1) == "batch sent"
    assert delivery.run(campaign.pk, 1) == "stale"

    assert len(resend.requests) == 1


def test_no_known_answer_within_a_day_is_never_sent_again(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = [(500, "application_error")] * 2
    _run(campaign)
    clock.now += timedelta(hours=22)
    assert _run(campaign) == "no answer"
    clock.now += timedelta(hours=1)

    assert _run(campaign) == "outcome unknown"
    _finish(campaign, clock)

    assert len(resend.requests) == 2
    assert set(outcomes(campaign).values()) == {"UNKNOWN"}
    assert _state(campaign) == ("SENT", "")


def _report(kind: str, address: str) -> None:
    """The provider's event about the campaign's mail to *address*."""
    log = EmailLog.objects.get(
        type_key="newsletter.campaign",
        recipient_hash=optout.address_hash(address),
    )
    process(
        f"evt-{log.uuid}",
        {
            "type": kind,
            "created_at": "2026-03-14T10:00:00.000Z",
            "data": {
                "email_id": "0a9a1a52-7c0f-4b55-9ac5-3f6f7a0c1d2e",
                "tags": {"schema": "acme", "log": str(log.uuid)},
                "bounce": {"type": "Permanent"},
            },
        },
        team=EmailSuppression.Team.OWN,
    )


@pytest.mark.parametrize(
    ("event", "became"),
    [("email.complained", "COMPLAINED"), ("email.bounced", "BOUNCED")],
)
@pytest.mark.parametrize("moment", ["uncertain", "cancelled", "23 hours"])
def test_who_reported_a_mail_of_unknown_outcome_gets_no_other(
    topic, sender, resend, three, clock, moment, event, became
):
    campaign = started(topic, sender)
    resend.script = ["lost"]
    assert _run(campaign) == "no answer"
    others = "SENT"
    if moment == "cancelled":
        sending.cancel(campaign.pk)
        assert _run(campaign) == "closed"
        others = "UNKNOWN"
    elif moment == "23 hours":
        clock.now += timedelta(hours=23)
        assert _run(campaign) == "outcome unknown"
        others = "UNKNOWN"

    _report(event, ADA)
    _finish(campaign, clock)

    assert outcomes(campaign) == {ADA: became, BOB: others, CY: others}
    assert resend.mailed == {ADA: 1, BOB: 1, CY: 1}
    _finish(started(topic, sender, name="Next"), clock)
    assert resend.mailed == {ADA: 1, BOB: 2, CY: 2}


@pytest.mark.parametrize(
    ("event", "status"),
    [
        ("email.delivered", "delivered"),
        ("email.bounced", "bounced"),
        ("email.complained", "complained"),
        ("email.failed", "failed"),
    ],
)
def test_a_report_before_key_used_leaves_a_whole_log_row(
    topic, sender, resend, three, clock, event, status
):
    campaign = started(topic, sender)
    resend.script = ["lost", ALREADY]
    assert _run(campaign) == "no answer"

    _report(event, ADA)
    clock.now += timedelta(minutes=1)
    assert _run(campaign) == "batch sent"

    log = EmailLog.objects.get(recipient_hash=optout.address_hash(ADA))
    assert (log.status, log.provider, log.sent_at) == (
        status,
        "resend",
        datetime(2026, 3, 14, 10, 0, tzinfo=UTC),
    )


def test_a_failure_reported_before_the_answer_stands(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.during = lambda: _report("email.failed", ADA)

    assert _run(campaign) == "batch sent"

    log = EmailLog.objects.get(recipient_hash=optout.address_hash(ADA))
    assert (log.status, log.sent_at) == ("failed", clock.now)


@pytest.mark.parametrize("answer", ["accepted", "key used"])
def test_bounces_before_the_answer_pause_the_campaign_once(
    topic, sender, resend, three, clock, answer
):
    for number in range(2):
        subscriber(topic, f"later-{number}@example.test")
    with (
        patch("newsletter.outcomes.BOUNCES_JUDGED_FROM", 3),
        patch("emails.transport.batch_limit", lambda: 3),
    ):
        campaign = started(topic, sender)
        if answer == "accepted":
            resend.during = lambda: _report("email.bounced", ADA)
        else:
            resend.script = ["lost", ALREADY]
            assert _run(campaign) == "no answer"
            _report("email.bounced", ADA)
            clock.now += timedelta(minutes=1)

        assert _run(campaign) == "paused: BOUNCES"

        assert _state(campaign) == ("PAUSED", "BOUNCES")
        # Continue accepts them: a batch without a report goes on.
        resend.during = None
        sending.resume(campaign.pk)
        assert _run(campaign) == "batch sent"


def test_a_repeat_nobody_answered_does_not_count_who_it_left_out(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    # The first request never arrives, the second does, without Bob.
    resend.script = [(500, "application_error"), "lost"]
    assert _run(campaign) == "no answer"
    three[1].unsubscribe()
    clock.now += timedelta(minutes=1)
    assert _run(campaign) == "no answer"
    three[2].unsubscribe()
    clock.now += timedelta(minutes=1)

    assert _run(campaign) == "batch sent"

    assert resend.mailed == {ADA: 1, CY: 1}
    assert outcomes(campaign) == {ADA: "SENT", BOB: "UNKNOWN", CY: "SENT"}
    log = EmailLog.objects.get(recipient_hash=optout.address_hash(BOB))
    assert log.status == "queued"


def test_a_refused_repeat_proves_nothing_about_who_it_left_out(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = ["lost", (429, "rate_limit_exceeded")]
    assert _run(campaign) == "no answer"
    three[1].unsubscribe()
    clock.now += timedelta(minutes=1)
    assert _run(campaign) == "provider busy"
    clock.now += timedelta(minutes=1)

    assert _run(campaign) == "batch sent"

    assert outcomes(campaign) == {ADA: "SENT", BOB: "SENT", CY: "SENT"}


def test_no_request_leaves_without_its_log_rows(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    with (
        patch.object(EmailLog, "save", side_effect=DatabaseError),
        pytest.raises(DatabaseError),
    ):
        _run(campaign)
    assert resend.requests == []

    assert _run(campaign) == "batch sent"

    assert resend.mailed == {ADA: 1, BOB: 1, CY: 1}


def test_a_store_that_no_longer_names_itself_is_paused(
    topic, sender, resend, three
):
    campaign = started(topic, sender)
    vat_id = Setting.objects.filter(name="INVOICE_SELLER_VAT_ID")
    vat_id.update(value_string="")

    assert _run(campaign) == "paused: LEGAL_DETAILS"
    with pytest.raises(sending.SendRefused):
        sending.resume(campaign.pk)
    assert resend.requests == []

    vat_id.update(value_string="123456789")
    sending.resume(campaign.pk)
    assert _run(campaign) == "batch sent"


def test_a_report_that_comes_before_the_answer_stands(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.during = lambda: _report("email.complained", ADA)

    assert _run(campaign) == "batch sent"

    log = EmailLog.objects.get(recipient_hash=optout.address_hash(ADA))
    assert log.status == "complained"
    assert log.sent_at == clock.now
    assert outcomes(campaign) == {ADA: "COMPLAINED", BOB: "SENT", CY: "SENT"}


def test_only_the_invalid_message_fails(topic, sender, resend, three, clock):
    campaign = started(topic, sender)
    resend.invalid = {BOB}

    _finish(campaign, clock)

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

    _finish(campaign, clock)

    assert _state(campaign) == ("PAUSED", "REFUSED")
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

    assert _run(campaign) == did

    campaign.refresh_from_db()
    assert campaign.next_batch_at == clock.now + waits
    assert resend.mailed == {}
    _finish(campaign, clock)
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

    _run(campaign)

    assert _state(campaign) == ("PAUSED", reason)
    # A month later the batch still goes out: it is known not to have.
    clock.now += timedelta(days=30)
    sending.resume(campaign.pk)
    _finish(campaign, clock)
    assert resend.mailed == Counter([ADA, BOB, CY])


def test_a_store_that_lost_its_key_is_paused(
    topic, sender, resend, store, three
):
    campaign = started(topic, sender)
    store.resend_api_key = ""
    store.save()

    # The notice cannot leave either: the dashboard says it.
    with patch("newsletter.tasks.tell_campaign_paused.apply_async"):
        _run(campaign)

    assert _state(campaign) == ("PAUSED", "SENDER_REFUSED")
    assert resend.requests == []


def test_a_mail_that_cannot_be_built_stops_before_any_request(
    topic, sender, resend, three
):
    campaign = started(topic, sender)
    with patch("newsletter.delivery.build_message", side_effect=KeyError("x")):
        _run(campaign)

    assert _state(campaign) == ("PAUSED", "CANNOT_BUILD")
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
        _run(campaign)

    assert resend.recipients() == [[BOB, CY]]


@pytest.mark.parametrize("press", [sending.pause, sending.cancel])
def test_a_stop_while_the_mails_are_built_sends_nothing(
    topic, sender, resend, three, press
):
    campaign = started(topic, sender)
    build = delivery.build_message

    def slow(*args):
        if _state(campaign)[0] == "SENDING":
            press(campaign.pk)
        return build(*args)

    with patch("newsletter.delivery.build_message", side_effect=slow):
        assert _run(campaign) == "stopped meanwhile"

    assert resend.requests == []


def test_cancel_during_a_request_keeps_its_answer(topic, sender, resend, three):
    set_store_setting_int("NEWSLETTER_DAILY_LIMIT", 2)
    campaign = started(topic, sender)
    resend.during = lambda: sending.cancel(campaign.pk)

    _run(campaign)
    assert _run(campaign) == "closed"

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

    _run(campaign)

    assert _state(campaign) == ("PAUSED", "STORE_SUSPENDED")
    assert resend.requests == []


def test_an_account_that_moved_is_mailed_and_logged_at_the_new_address(
    topic, sender, resend, clock
):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    campaign = started(topic, sender)
    resend.script = [(429, "rate_limit_exceeded")]
    _run(campaign)
    account.email = BOB
    account.save()

    _finish(campaign, clock)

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

        _finish(started(topic, sender), clock)

        assert [len(to) for to in resend.recipients()] == [2, 2, 1]
        assert sent == ["14 12:00", "15 10:00", "16 10:00"]

    def test_neither_athens_nor_utcs_day_passes_the_limit(
        self, topic, sender, resend, clock
    ):
        # 23:30 in Athens, 21:30 UTC: two go out.
        clock.now = datetime(2026, 3, 14, 21, 30, tzinfo=UTC)
        campaign = started(topic, sender)
        _run(campaign)
        # 00:30 in Athens, a new day there, the same one at Resend.
        clock.now = datetime(2026, 3, 14, 22, 30, tzinfo=UTC)
        campaign.refresh_from_db()

        assert daily.room(clock.now) == 0
        assert _run(campaign) == "day's limit reached"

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
        _run(first)
        sending.cancel(first.pk)
        second = started(topic, sender, name="Second")

        assert _run(second) == "day's limit reached"

    def _lost_yesterday(self, topic, sender, resend, clock):
        """A campaign paused with yesterday's batch of two uncertain, and
        what another one sent today."""
        first = started(topic, sender)
        resend.script = [(500, "application_error")]
        assert _run(first) == "no answer"
        sending.pause(first.pk)
        clock.now += timedelta(hours=22)
        second = started(topic, sender, name="Second")
        assert _run(second) == "batch sent"
        sending.cancel(second.pk)
        sending.resume(first.pk)
        return first

    def test_yesterdays_uncertain_batch_waits_for_room_today(
        self, topic, sender, resend, clock
    ):
        first = self._lost_yesterday(topic, sender, resend, clock)

        assert _run(first) == "day's limit reached"

        assert sum(resend.mailed.values()) == 2
        first.refresh_from_db()
        clock.now = first.next_batch_at
        assert _run(first) == "outcome unknown"
        assert sum(resend.mailed.values()) == 2

    @pytest.mark.parametrize("settled", ["key used", "cancelled", "paused"])
    def test_a_batch_counts_on_the_day_of_its_last_request(
        self, topic, sender, resend, clock, settled
    ):
        campaign = started(topic, sender)
        resend.script = [(500, "application_error"), "lost", ALREADY]
        assert _run(campaign) == "no answer"
        clock.now += timedelta(hours=22)
        assert _run(campaign) == "no answer"
        assert sum(resend.mailed.values()) == 2
        clock.now += timedelta(minutes=1)

        if settled == "key used":
            assert _run(campaign) == "batch sent"
        else:
            if settled == "cancelled":
                sending.cancel(campaign.pk)
                assert _run(campaign) == "closed"
            else:
                sending.pause(campaign.pk)
            campaign = started(topic, sender, name="Second")

        assert _run(campaign) == "day's limit reached"
        assert sum(resend.mailed.values()) == 2

    def test_todays_uncertain_batch_is_repeated_within_the_limit(
        self, topic, sender, resend, clock
    ):
        campaign = started(topic, sender)
        resend.script = [(500, "application_error")]
        assert _run(campaign) == "no answer"
        clock.now += timedelta(minutes=1)

        assert _run(campaign) == "batch sent"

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
        _run(started(topic, sender))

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
        _run(campaign)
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

        assert _run(campaign) == "closed"
        assert self._queued() == []


class TestOverSmtp:
    """Staging: one message for each request, and no idempotency key."""

    def test_each_gets_one_mail(self, topic, sender, three, clock):
        campaign = started(topic, sender)

        _finish(campaign, clock)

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
            _run(campaign)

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
            _run(campaign)

        _finish(campaign, clock)

        assert outcomes(campaign) == {ADA: "UNKNOWN", BOB: "SENT", CY: "SENT"}


def test_the_store_is_told_why_it_stopped(topic, sender, resend, three, clock):
    campaign = started(topic, sender)
    resend.script = [(429, "monthly_quota_exceeded")]
    with patch("newsletter.tasks.tell_campaign_paused.apply_async") as told:
        _run(campaign)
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
