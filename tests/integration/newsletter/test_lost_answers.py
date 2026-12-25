"""A batch whose answer was lost, or came after the provider's own report:
nobody gets a second mail, and what the provider said stands."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from emails import optout
from emails.models import EmailLog
from newsletter import sending
from tests.integration.newsletter.conftest import (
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
    report,
    run,
    state,
)

pytestmark = pytest.mark.django_db


def test_a_lost_answer_sends_nobody_a_second_mail(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = ["lost"]

    assert run(campaign) == "no answer"
    assert set(outcomes(campaign).values()) == {"PENDING"}
    # The tokens are signed at another second: another body, the same key.
    clock.now += timedelta(minutes=2)
    finish(campaign, clock)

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
    run(campaign)
    three[1].unsubscribe()
    clock.now += timedelta(minutes=2)

    finish(campaign, clock)

    # They did get it: the first request had gone out with them in it.
    assert resend.mailed == Counter([ADA, BOB, CY])
    assert outcomes(campaign) == {ADA: "SENT", BOB: "SENT", CY: "SENT"}
    assert set(EmailLog.objects.values_list("status", flat=True)) == {"sent"}


def test_a_request_that_never_arrived_is_sent(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = [(503, "service_unavailable")]

    assert run(campaign) == "no answer"
    three[1].unsubscribe()
    finish(campaign, clock)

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
        run(campaign)

    clock.now += timedelta(minutes=2)
    finish(campaign, clock)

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
        run(campaign)
    assert resend.requests == []

    finish(campaign, clock)

    assert resend.mailed == Counter([ADA, BOB, CY])


def test_no_known_answer_within_a_day_is_never_sent_again(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = [(500, "application_error")] * 2
    run(campaign)
    clock.now += timedelta(hours=22)
    assert run(campaign) == "no answer"
    clock.now += timedelta(hours=1)

    assert run(campaign) == "outcome unknown"
    finish(campaign, clock)

    assert len(resend.requests) == 2
    assert set(outcomes(campaign).values()) == {"UNKNOWN"}
    assert state(campaign) == ("SENT", "")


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
    assert run(campaign) == "no answer"
    others = "SENT"
    if moment == "cancelled":
        sending.cancel(campaign.pk)
        assert run(campaign) == "closed"
        others = "UNKNOWN"
    elif moment == "23 hours":
        clock.now += timedelta(hours=23)
        assert run(campaign) == "outcome unknown"
        others = "UNKNOWN"

    report(event, ADA)
    finish(campaign, clock)

    assert outcomes(campaign) == {ADA: became, BOB: others, CY: others}
    assert resend.mailed == {ADA: 1, BOB: 1, CY: 1}
    finish(started(topic, sender, name="Next"), clock)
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
    assert run(campaign) == "no answer"

    report(event, ADA)
    clock.now += timedelta(minutes=1)
    assert run(campaign) == "batch sent"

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
    resend.during = lambda: report("email.failed", ADA)

    assert run(campaign) == "batch sent"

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
            resend.during = lambda: report("email.bounced", ADA)
        else:
            resend.script = ["lost", ALREADY]
            assert run(campaign) == "no answer"
            report("email.bounced", ADA)
            clock.now += timedelta(minutes=1)

        assert run(campaign) == "paused: BOUNCES"

        assert state(campaign) == ("PAUSED", "BOUNCES")
        # Continue accepts them: a batch without a report goes on.
        resend.during = None
        sending.resume(campaign.pk)
        assert run(campaign) == "batch sent"


def test_a_repeat_nobody_answered_does_not_count_who_it_left_out(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    # The first request never arrives, the second does, without Bob.
    resend.script = [(500, "application_error"), "lost"]
    assert run(campaign) == "no answer"
    three[1].unsubscribe()
    clock.now += timedelta(minutes=1)
    assert run(campaign) == "no answer"
    three[2].unsubscribe()
    clock.now += timedelta(minutes=1)

    assert run(campaign) == "batch sent"

    assert resend.mailed == {ADA: 1, CY: 1}
    assert outcomes(campaign) == {ADA: "SENT", BOB: "UNKNOWN", CY: "SENT"}
    log = EmailLog.objects.get(recipient_hash=optout.address_hash(BOB))
    assert log.status == "queued"


def test_a_refused_repeat_proves_nothing_about_who_it_left_out(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.script = ["lost", (429, "rate_limit_exceeded")]
    assert run(campaign) == "no answer"
    three[1].unsubscribe()
    clock.now += timedelta(minutes=1)
    assert run(campaign) == "provider busy"
    clock.now += timedelta(minutes=1)

    assert run(campaign) == "batch sent"

    assert outcomes(campaign) == {ADA: "SENT", BOB: "SENT", CY: "SENT"}


def test_a_report_that_comes_before_the_answer_stands(
    topic, sender, resend, three, clock
):
    campaign = started(topic, sender)
    resend.during = lambda: report("email.complained", ADA)

    assert run(campaign) == "batch sent"

    log = EmailLog.objects.get(recipient_hash=optout.address_hash(ADA))
    assert log.status == "complained"
    assert log.sent_at == clock.now
    assert outcomes(campaign) == {ADA: "COMPLAINED", BOB: "SENT", CY: "SENT"}
