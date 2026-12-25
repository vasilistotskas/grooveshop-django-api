"""Whom a campaign may be mailed to (``docs/emails/topics.md``)."""

from __future__ import annotations

import pytest
from django.utils import timezone

from emails import optout
from emails.models import (
    EVERY_MARKETING_TYPE,
    MARKETING_WITHOUT_CONSENT,
    EmailOptOut,
    EmailSuppression,
)
from newsletter import audience
from tests.integration.newsletter.conftest import campaign_of, subscriber
from user.factories import UserAccountFactory
from user.models import UserSubscription

pytestmark = pytest.mark.django_db

Status = UserSubscription.SubscriptionStatus


def _hashes(topic) -> set[str]:
    return {reader.address_hash for reader in audience.readers(topic)}


def _hold(address: str, scope: str) -> None:
    EmailSuppression.objects.create(
        address_hash=optout.address_hash(address),
        reason=EmailSuppression.Reason.HARD_BOUNCE,
        scope=scope,
        team=EmailSuppression.Team.OWN,
    )


@pytest.mark.parametrize(
    ("requires", "confirmed", "status", "read"),
    [
        (True, True, Status.ACTIVE, True),
        (True, False, Status.ACTIVE, False),
        (False, False, Status.ACTIVE, True),
        (True, True, Status.UNSUBSCRIBED, False),
        (True, True, Status.BOUNCED, False),
        (True, False, Status.PENDING, False),
    ],
)
def test_only_an_active_row_confirmed_where_the_topic_asks_for_it(
    topic, requires, confirmed, status, read
):
    topic.requires_confirmation = requires
    topic.save()
    subscriber(
        topic,
        "ada@example.test",
        status=status,
        confirmed_at=timezone.now() if confirmed else None,
    )

    assert _hashes(topic) == (
        {optout.address_hash("ada@example.test")} if read else set()
    )


@pytest.mark.parametrize(
    "closed", [{"is_active": False}, {"category": "ACCOUNT"}]
)
def test_a_topic_that_takes_no_campaign_has_no_readers(topic, closed):
    subscriber(topic, "ada@example.test")
    for name, value in closed.items():
        setattr(topic, name, value)
    topic.save()

    assert audience.readers(topic) == []


def test_a_refusal_of_all_marketing_and_a_suppression_stop_it(topic):
    for name in ("all", "unasked", "bounced", "complained", "ada"):
        subscriber(topic, f"{name}@example.test")
    link = EmailOptOut.Source.LINK
    optout.opt_out("all@example.test", EVERY_MARKETING_TYPE, source=link)
    # What they never asked for: a newsletter they confirmed is not that.
    optout.opt_out(
        "unasked@example.test", MARKETING_WITHOUT_CONSENT, source=link
    )
    _hold("bounced@example.test", EmailSuppression.Scope.ALL)
    _hold("complained@example.test", EmailSuppression.Scope.MARKETING)

    assert _hashes(topic) == {
        optout.address_hash("unasked@example.test"),
        optout.address_hash("ada@example.test"),
    }


def test_one_mailbox_is_one_reader_by_the_accounts_row(topic):
    subscriber(topic, "Ada@example.test", language="en")
    account = UserAccountFactory(email="ada@example.test", language_code="el")
    own = subscriber(topic, "", user=account, language="")

    [reader] = audience.readers(topic)

    assert reader == audience.Reader(
        subscription_id=own.pk,
        address_hash=optout.address_hash("ada@example.test"),
        mailbox="ada@example.test",
        language="el",
    )


def test_the_language_is_the_subscriptions_then_the_stores(topic):
    subscriber(topic, "ada@example.test", language="en")
    subscriber(topic, "bob@example.test", language="")

    found = audience.audience_of(campaign_of(topic))
    assert found.languages() == {"en": 1, "el": 1}
