"""No subscription without its click, and an opt-out honoured in the widest
sense."""

from __future__ import annotations

import pytest
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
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
    NewsletterFormOutcome,
    confirm_subscription,
    subscribe_email_to_newsletter,
    unsubscribe_from_all_marketing,
)
from user.services.subscription_claim import claim_guest_subscriptions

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


def test_an_older_link_does_not_lift_a_refusal_said_again(campaign):
    _stop = optout.opt_out
    _stop(ADDRESS, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK)
    row = _pending(user=None, email=ADDRESS, topic=_topic())
    _stop(ADDRESS, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.STAFF)

    confirm_subscription(row, row.confirmation_token, ip=None)

    assert optout.is_opted_out(ADDRESS, campaign) is True


def test_stop_all_finds_the_owner_of_an_already_ended_row(campaign):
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
    UserSubscription.objects.get().unsubscribe()

    _stop_all_link(token)

    assert _refused(NEW) is True
    user.refresh_from_db()
    assert user.marketing_opted_out_at is not None


def test_a_merged_rows_links_reach_the_row_that_stayed(campaign):
    topic = _topic()
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    kept = UserSubscriptionFactory(user=user, topic=topic)
    guest = UserSubscriptionFactory(user=None, email=ADDRESS, topic=topic)
    token = optout.make_token(
        ADDRESS,
        campaign.key,
        subscription=optout.TopicSubscription(guest.uuid, topic.pk),
    )
    claim_guest_subscriptions(user, ADDRESS)

    kept.refresh_from_db()
    assert kept.uuid == guest.uuid
    subscription = optout.read_token(token).subscription
    assert subscription is not None
    assert subscription.uuid == kept.uuid


@pytest.mark.parametrize("status_before", [Status.PENDING, Status.ACTIVE])
def test_an_unproven_new_address_is_asked_again(
    status_before, open_email_gates
):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    row = UserSubscriptionFactory(
        user=user,
        topic=_topic(requires_confirmation=True),
        status=status_before,
        confirmation_token="old-token",
    )

    user.email = NEW
    user.save(update_fields=["email"])

    row.refresh_from_db()
    assert row.status == Status.PENDING
    assert row.confirmation_token not in ("", "old-token")
    assert [each.to for each in mail.outbox] == [[NEW]]


def test_capitals_alone_ask_nothing_again(open_email_gates):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    row = UserSubscriptionFactory(
        user=user, topic=_topic(requires_confirmation=True)
    )

    user.email = ADDRESS.upper()
    user.save(update_fields=["email"])

    row.refresh_from_db()
    assert row.status == Status.ACTIVE
    assert mail.outbox == []


@pytest.mark.parametrize(
    ("before", "after", "row", "refused"),
    [
        ("SYSTEM", "MARKETING", {}, "category"),
        ("ACCOUNT", "OTHER", {}, "category"),
        ("NEWSLETTER", "NEWSLETTER", {}, "requires_confirmation"),
        ("NEWSLETTER", "NEWSLETTER", {"confirmed": True}, None),
    ],
)
def test_a_topic_edit_never_makes_someone_mailable(before, after, row, refused):
    topic = _topic(category=before, requires_confirmation=True)
    UserSubscriptionFactory(
        topic=topic,
        confirmed_at=timezone.now() if row else None,
    )
    needs_click = before != "NEWSLETTER"
    topic.category = after
    topic.requires_confirmation = needs_click

    errors = topic.unsafe_changes(
        category=after, requires_confirmation=needs_click
    )

    assert list(errors) == ([refused] if refused else [])


def test_the_admin_form_path_refuses_it_too():
    topic = _topic(category="SYSTEM")
    UserSubscriptionFactory(topic=topic)
    topic.category = "MARKETING"

    with pytest.raises(ValidationError) as refused:
        topic.full_clean()

    assert "category" in refused.value.message_dict


def test_an_active_row_without_its_click_can_still_confirm(open_email_gates):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    topic = _topic(requires_confirmation=True)
    row = UserSubscriptionFactory(user=user, topic=topic)

    response = _client(user).post(
        reverse("user-subscription-list"), {"topic": topic.pk}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED
    row.refresh_from_db()
    assert row.status == Status.PENDING
    assert [each.to for each in mail.outbox] == [[ADDRESS]]


def test_the_form_asks_an_unconfirmed_active_row_to_confirm():
    topic = _topic(requires_confirmation=True)
    UserSubscriptionFactory(user=None, email=ADDRESS, topic=topic)

    result = subscribe_email_to_newsletter(
        topic=topic,
        email=ADDRESS,
        consent_text="Yes.",
        consent_ip=None,
        consent_user_agent="",
        language="en",
        consented_at=timezone.now(),
    )

    assert result is not None
    assert result.outcome == NewsletterFormOutcome.ARMED


def test_a_merge_keeps_the_confirmed_one_of_two_active_rows():
    topic = _topic(requires_confirmation=True)
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    UserSubscriptionFactory(user=user, topic=topic)
    UserSubscriptionFactory(
        user=None, email=ADDRESS, topic=topic, confirmed_at=timezone.now()
    )

    claim_guest_subscriptions(user, ADDRESS)

    assert UserSubscription.objects.get().confirmed_at is not None


@pytest.mark.parametrize(
    "source", [EmailOptOut.Source.LINK, EmailOptOut.Source.STAFF]
)
def test_no_confirmation_goes_to_a_new_address_that_refused(
    source, campaign, open_email_gates
):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    row = UserSubscriptionFactory(
        user=user, topic=_topic(requires_confirmation=True)
    )
    optout.opt_out(NEW, EVERY_MARKETING_TYPE, source=source)

    user.email = NEW
    user.save(update_fields=["email"])

    row.refresh_from_db()
    assert row.status == Status.PENDING
    assert mail.outbox == []
