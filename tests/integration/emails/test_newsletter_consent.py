"""No subscription without its click, and an opt-out honoured in the widest
sense."""

from __future__ import annotations

import pytest
from django.core import mail
from django.db import transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from emails import optout
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut
from emails.registry import registry
from emails.types import Kind
from tests.utils.concurrency import in_thread
from tests.utils.emails import probe
from user.factories.account import UserAccountFactory
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models.subscription import (
    ConfirmOutcome,
    SubscriptionTopic,
    UserSubscription,
)
from user.services.subscription import (
    claim_guest_subscriptions,
    confirm_subscription,
    unsubscribe_from_all_marketing,
)

pytestmark = pytest.mark.django_db

Status = UserSubscription.SubscriptionStatus
Category = SubscriptionTopic.TopicCategory
ADDRESS = "reader@example.test"
NEW = "new@example.test"


@pytest.fixture
def campaign(monkeypatch):
    each = probe("probe.campaign", kind=Kind.MARKETING, by_topic=True)
    monkeypatch.setitem(registry._types, each.key, each)
    return each


def _topic(**fields):
    return SubscriptionTopicFactory(
        **{"category": Category.NEWSLETTER, **fields}
    )


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def _stop_all_link(token):
    response = APIClient().post(
        reverse("email-unsubscribe-all", kwargs={"token": token})
    )
    assert response.status_code == status.HTTP_200_OK


def _refused(address):
    return EmailOptOut.objects.filter(
        address_hash=optout.address_hash(address),
        type_key=EVERY_MARKETING_TYPE,
    ).exists()


def _pending(**fields):
    row = UserSubscriptionFactory(status=Status.PENDING, **fields)
    row.arm_confirmation()
    row.save()
    return row


@pytest.mark.parametrize(
    ("needs_click", "expected"),
    [(True, Status.PENDING), (False, Status.ACTIVE)],
)
def test_the_create_endpoint_subscribes_by_the_topics_rule(
    needs_click, expected, open_email_gates
):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    topic = _topic(requires_confirmation=needs_click)

    response = _client(user).post(
        reverse("user-subscription-list"), {"topic": topic.pk}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED
    row = UserSubscription.objects.get()
    assert (row.status, response.data["status"]) == (expected, expected)
    assert row.confirmed_at is None
    assert len(mail.outbox) == (1 if needs_click else 0)


def test_the_create_endpoint_takes_up_an_ended_row_again(open_email_gates):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    topic = _topic(requires_confirmation=True)
    row = UserSubscriptionFactory(
        user=user, topic=topic, status=Status.UNSUBSCRIBED
    )

    response = _client(user).post(
        reverse("user-subscription-list"),
        {"topic": topic.pk, "metadata": {"from": "app"}},
        format="json",
    )

    assert response.status_code == status.HTTP_201_CREATED
    row.refresh_from_db()
    assert (row.status, row.metadata) == (Status.PENDING, {"from": "app"})


def test_a_row_cannot_be_moved_to_another_topic():
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    row = UserSubscriptionFactory(user=user, topic=_topic())
    other = _topic(requires_confirmation=True)
    url = reverse("user-subscription-detail", args=[row.pk])

    moved = _client(user).patch(url, {"topic": other.pk}, format="json")
    kept = _client(user).patch(
        url, {"topic": row.topic_id, "metadata": {"a": 1}}, format="json"
    )

    assert moved.status_code == status.HTTP_400_BAD_REQUEST
    assert kept.status_code == status.HTTP_200_OK
    row.refresh_from_db()
    assert (row.topic_id != other.pk, row.metadata) == (True, {"a": 1})


def test_stop_all_from_an_old_mail_covers_the_accounts_address_today():
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    token = optout.make_token(ADDRESS, EVERY_MARKETING_TYPE)
    user.email = NEW
    user.save(update_fields=["email"])

    _stop_all_link(token)

    assert (_refused(ADDRESS), _refused(NEW)) == (True, True)


def test_stop_all_follows_the_mails_own_row_into_its_account(campaign):
    topic = _topic()
    guest = UserSubscriptionFactory(user=None, email=ADDRESS, topic=topic)
    token = optout.make_token(
        ADDRESS,
        campaign.key,
        subscription=optout.TopicSubscription(guest.uuid, topic.pk),
    )
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    claim_guest_subscriptions(user, ADDRESS)
    user.email = NEW
    user.save(update_fields=["email"])

    _stop_all_link(token)

    assert (_refused(ADDRESS), _refused(NEW)) == (True, True)


def test_a_link_sent_before_a_refusal_lifts_nothing(campaign):
    row = _pending(user=None, email=ADDRESS, topic=_topic())
    # Recorded after the link went out (by staff, or a spam complaint).
    optout.opt_out(
        ADDRESS, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.STAFF
    )

    outcome = confirm_subscription(row, row.confirmation_token, ip=None)

    assert outcome == ConfirmOutcome.CONFIRMED
    assert optout.is_opted_out(ADDRESS, campaign) is True


@pytest.mark.django_db(transaction=True)
def test_a_click_that_meets_stop_all_confirms_nothing(campaign):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    row = _pending(user=user, topic=_topic())
    read_before = UserSubscription.objects.select_related("user", "topic").get(
        pk=row.pk
    )
    claims = optout.read_token(optout.make_token(ADDRESS, EVERY_MARKETING_TYPE))
    outcomes: list[str] = []
    failures: list[BaseException] = []

    with transaction.atomic():
        unsubscribe_from_all_marketing(claims, source=EmailOptOut.Source.LINK)
        click = in_thread(
            lambda: outcomes.append(
                confirm_subscription(
                    read_before, row.confirmation_token, ip=None
                )
            ),
            failures,
        )
        assert click.blocked_within(10)
    click.finish(30)

    assert failures == []
    assert outcomes == [ConfirmOutcome.INVALID]
    row.refresh_from_db()
    assert row.status == Status.UNSUBSCRIBED
    assert optout.is_opted_out(ADDRESS, campaign) is True
