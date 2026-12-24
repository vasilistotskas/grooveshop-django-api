"""Subscribing again after "stop all marketing emails": the later consent
wins, for the mail sent by topic and for nothing else."""

from __future__ import annotations

from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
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
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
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
    SubscribeOutcome,
    confirm_subscription,
    lock_account,
    set_marketing_preferences,
    subscribe_account,
    subscribe_email_to_newsletter,
)

pytestmark = pytest.mark.django_db

Status = UserSubscription.SubscriptionStatus
Category = SubscriptionTopic.TopicCategory
ADDRESS = "reader@example.test"


@pytest.fixture
def types(monkeypatch):
    """A marketing type sent by topic and one that is not, added to the real
    catalogue: the flows below send its confirmation mails."""
    campaign = probe("probe.campaign", kind=Kind.MARKETING, by_topic=True)
    offer = probe("probe.offer", kind=Kind.MARKETING)
    for each in (campaign, offer):
        monkeypatch.setitem(registry._types, each.key, each)
    return campaign, offer


@pytest.fixture
def a_store():
    """This suite's schema is ``public``, where nobody proves an address."""
    previous = bind_store_tenant(store_tenant("consent_store"))
    yield
    unbind_store_tenant(previous)


@pytest.fixture
def topic():
    return SubscriptionTopicFactory(
        category=Category.NEWSLETTER, requires_confirmation=True
    )


def _stop_all(address=ADDRESS):
    optout.opt_out(
        address, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.LINK
    )


def _guest(topic, **fields):
    return UserSubscriptionFactory(
        user=None, email=ADDRESS, topic=topic, **fields
    )


def _submit(topic):
    return subscribe_email_to_newsletter(
        topic=topic,
        email=ADDRESS,
        consent_text="I want the newsletter.",
        consent_ip=None,
        consent_user_agent="",
        language="en",
        consented_at=timezone.now(),
    )


def _click(subscription):
    subscription.refresh_from_db()
    response = APIClient().post(
        reverse(
            "user-subscription-confirm-by-token",
            args=[subscription.confirmation_token],
        )
    )
    assert response.status_code == status.HTTP_200_OK
    subscription.refresh_from_db()
    assert subscription.status == Status.ACTIVE


def _assert_only_topic_mail_came_back(types, address=ADDRESS):
    campaign, offer = types
    assert optout.is_opted_out(address, campaign) is False
    assert optout.is_opted_out(address, offer) is True


def test_the_form_asks_a_refused_address_again_and_the_click_lifts_it(
    types, topic
):
    row = _guest(topic)
    _stop_all()

    result = _submit(topic)

    assert result is not None
    assert result.outcome == NewsletterFormOutcome.ARMED
    row.refresh_from_db()
    assert row.status == Status.PENDING
    _click(row)
    _assert_only_topic_mail_came_back(types)


def test_the_form_still_says_already_subscribed_without_a_refusal(types, topic):
    _guest(topic, confirmed_at=timezone.now())

    result = _submit(topic)

    assert result is not None
    assert result.outcome == NewsletterFormOutcome.ALREADY_SUBSCRIBED


def test_the_form_asks_no_more_than_once_in_the_cooldown(types, topic):
    row = _guest(topic, confirmation_sent_at=timezone.now())
    _stop_all()

    assert _submit(topic) is None

    row.refresh_from_db()
    assert row.status == Status.ACTIVE
    row.confirmation_sent_at = timezone.now() - timedelta(minutes=11)
    row.save(update_fields=["confirmation_sent_at"])
    assert _submit(topic).outcome == NewsletterFormOutcome.ARMED


def test_an_account_gets_its_flag_back_only_when_nothing_is_refused(
    monkeypatch, topic
):
    campaign = probe("probe.campaign", kind=Kind.MARKETING, by_topic=True)
    # The one marketing type there is: nothing else stays refused.
    monkeypatch.setattr(
        registry,
        "_types",
        {
            each.key: each
            for each in (*registry.all_types(), campaign)
            if not each.opt_out_applies or each.by_topic
        },
    )
    user = UserAccountFactory(
        email=ADDRESS,
        num_addresses=0,
        marketing_opted_out_at=timezone.now(),
    )
    row = UserSubscriptionFactory(user=user, topic=topic)
    _stop_all()

    result = subscribe_account(user, topic)

    assert result.outcome == SubscribeOutcome.PENDING_CONFIRMATION
    _click(row)
    assert optout.is_opted_out(ADDRESS, campaign) is False
    user.refresh_from_db()
    assert user.marketing_opted_out_at is None


def test_the_account_confirm_lifts_it_too(types, topic):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    _stop_all()
    row = UserSubscriptionFactory(user=user, topic=topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()
    client = APIClient()
    client.force_authenticate(user)

    response = client.post(
        reverse("user-subscription-confirm", args=[row.pk]),
        {"token": row.confirmation_token},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    _assert_only_topic_mail_came_back(types)


def test_a_topic_without_confirmation_lifts_it_at_once(types):
    topic = SubscriptionTopicFactory(category=Category.PROMOTIONAL)
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    UserSubscriptionFactory(user=user, topic=topic)
    _stop_all()

    result = subscribe_account(user, topic)

    assert result.outcome == SubscribeOutcome.SUBSCRIBED
    _assert_only_topic_mail_came_back(types)


@pytest.mark.parametrize("category", [Category.ACCOUNT, Category.OTHER])
def test_a_topic_no_campaign_is_written_to_lifts_nothing(types, category):
    campaign, _offer = types
    topic = SubscriptionTopicFactory(
        category=category, requires_confirmation=True
    )
    _stop_all()
    row = _guest(topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()

    _click(row)

    assert optout.is_opted_out(ADDRESS, campaign) is True


def test_a_signed_in_form_does_not_claim_a_refused_address_is_subscribed(
    types, topic, open_email_gates
):
    topic.is_default = True
    topic.save(update_fields=["is_default"])
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    EmailAddress.objects.create(
        user=user, email=ADDRESS, verified=True, primary=True
    )
    UserSubscriptionFactory(user=user, topic=topic)
    _stop_all()
    client = APIClient()
    client.force_authenticate(user)

    response = client.post(
        reverse("user-subscription-newsletter"),
        {"email": ADDRESS, "consent": True, "consentText": "Yes."},
        format="json",
    )

    assert response.data["status"] == "pending_confirmation"
    assert UserSubscription.objects.get(user=user).status == Status.PENDING
    assert [each.to for each in mail.outbox] == [[ADDRESS]]


def test_a_link_sent_before_stop_all_no_longer_confirms(types, topic):
    row = _guest(topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()
    token = optout.make_token(ADDRESS, "probe.offer")
    assert (
        APIClient()
        .post(reverse("email-unsubscribe-all", kwargs={"token": token}))
        .status_code
        == status.HTTP_200_OK
    )

    response = APIClient().post(
        reverse(
            "user-subscription-confirm-by-token",
            args=[row.confirmation_token],
        )
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    row.refresh_from_db()
    assert row.status == Status.UNSUBSCRIBED
    assert optout.is_opted_out(ADDRESS, types[0]) is True


def test_lifting_the_refusal_ends_the_mailboxs_other_topics(types, topic):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    again = UserSubscriptionFactory(user=user, topic=topic)
    other = UserSubscriptionFactory(
        user=user,
        topic=SubscriptionTopicFactory(category=Category.MARKETING),
    )
    service = UserSubscriptionFactory(
        user=user,
        topic=SubscriptionTopicFactory(category=Category.ACCOUNT),
    )
    elsewhere = UserSubscriptionFactory(
        user=None,
        email="someone-else@example.test",
        topic=other.topic,
    )
    # Recorded by staff: it ends no subscription.
    _stop_all()

    subscribe_account(user, topic)
    _click(again)

    for row in (again, other, service, elsewhere):
        row.refresh_from_db()
    assert [again.status, other.status, service.status, elsewhere.status] == [
        Status.ACTIVE,
        Status.UNSUBSCRIBED,
        Status.ACTIVE,
        Status.ACTIVE,
    ]


def test_the_flag_clears_when_only_topic_mail_stays_refused(monkeypatch):
    campaign = probe("probe.campaign", kind=Kind.MARKETING, by_topic=True)
    offer = probe("probe.offer", kind=Kind.MARKETING)
    monkeypatch.setattr(
        registry, "_types", {each.key: each for each in (campaign, offer)}
    )
    user = UserAccountFactory(
        email=ADDRESS,
        num_addresses=0,
        marketing_opted_out_at=timezone.now(),
    )
    _stop_all()

    set_marketing_preferences(user.pk, choices={offer.key: True})

    user.refresh_from_db()
    assert user.marketing_opted_out_at is None
    assert optout.is_opted_out(ADDRESS, campaign) is True


def test_a_click_on_a_row_read_before_it_ended_confirms_nothing(topic):
    row = _guest(topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()
    token = row.confirmation_token
    UserSubscription.objects.get(pk=row.pk).unsubscribe()

    outcome = confirm_subscription(row, token, ip=None)

    assert outcome == ConfirmOutcome.INVALID
    row.refresh_from_db()
    assert row.status == Status.UNSUBSCRIBED


def test_a_click_on_a_deleted_row_confirms_nothing(topic):
    row = _guest(topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()
    UserSubscription.objects.filter(pk=row.pk).delete()

    assert (
        confirm_subscription(row, row.confirmation_token, ip=None)
        == ConfirmOutcome.INVALID
    )


@pytest.mark.django_db(transaction=True)
def test_a_click_waits_for_the_account_and_reads_the_row_after(types, topic):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    row = UserSubscriptionFactory(user=user, topic=topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()
    read_before = UserSubscription.objects.select_related("user", "topic").get(
        pk=row.pk
    )
    outcomes: list[str] = []
    failures: list[BaseException] = []

    with transaction.atomic():
        lock_account(user.pk)
        click = in_thread(
            lambda: outcomes.append(
                confirm_subscription(
                    read_before, row.confirmation_token, ip=None
                )
            ),
            failures,
        )
        assert click.blocked_within(10)
        UserSubscription.objects.get(pk=row.pk).unsubscribe()
    click.finish(30)

    assert failures == []
    assert outcomes == [ConfirmOutcome.INVALID]
    row.refresh_from_db()
    assert row.status == Status.UNSUBSCRIBED


@pytest.mark.django_db(transaction=True)
def test_an_account_subscribing_waits_for_the_account(topic):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    failures: list[BaseException] = []

    with transaction.atomic():
        lock_account(user.pk)
        subscribing = in_thread(
            lambda: subscribe_account(user, topic), failures
        )
        assert subscribing.blocked_within(10)
    subscribing.finish(30)

    assert failures == []
    assert UserSubscription.objects.filter(user=user, topic=topic).exists()


def test_an_account_subscribing_is_judged_by_its_address_now(types):
    topic = SubscriptionTopicFactory(category=Category.PROMOTIONAL)
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    # The request read the account before its address changed.
    read_before = type(user).objects.get(pk=user.pk)
    user.email = "new@example.test"
    user.save(update_fields=["email"])
    _stop_all("new@example.test")

    subscribe_account(read_before, topic)

    _assert_only_topic_mail_came_back(types, "new@example.test")


def test_a_click_lifts_the_refusal_of_the_address_the_account_has_now(
    types, topic, a_store
):
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    _stop_all("new@example.test")
    row = UserSubscriptionFactory(user=user, topic=topic, status=Status.PENDING)
    row.arm_confirmation()
    row.save()
    read_before = UserSubscription.objects.select_related("user", "topic").get(
        pk=row.pk
    )
    # A change the account proved: an unproven one kills the link.
    EmailAddress.objects.create(
        user=user, email="new@example.test", verified=True
    )
    user.email = "new@example.test"
    user.save(update_fields=["email"])

    confirm_subscription(read_before, row.confirmation_token, ip=None)

    _assert_only_topic_mail_came_back(types, "new@example.test")
