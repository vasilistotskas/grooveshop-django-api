"""A newsletter's unsubscribe ends one topic, and "stop all" ends every
subscription of the mailbox (``EmailType.by_topic``)."""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from emails import optout
from emails.headers import build_headers
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut
from emails.preferences import offered_types
from emails.recipients import Recipient, TopicSubscription
from emails.send import deliver_to
from emails.types import Audience, Kind, MarketingBasis
from tests.utils.emails import probe, probe_object
from user.factories.account import UserAccountFactory
from user.factories.subscription import (
    SubscriptionTopicFactory,
    UserSubscriptionFactory,
)
from user.models.subscription import UserSubscription
from user.services.subscription_claim import claim_guest_subscriptions

pytestmark = pytest.mark.django_db

Status = UserSubscription.SubscriptionStatus
CAMPAIGN = "probe.campaign"
OFFER = "probe.offer"
ADDRESS = "reader@example.test"


@pytest.fixture
def types(catalogue):
    campaign = probe(CAMPAIGN, kind=Kind.MARKETING, by_topic=True)
    offer = probe(OFFER, kind=Kind.MARKETING)
    catalogue(campaign, offer)
    return campaign, offer


def _guest(topic, email=ADDRESS, **fields):
    return UserSubscriptionFactory(
        user=None, email=email, topic=topic, **fields
    )


def _account(topic, user=None, **fields):
    user = user or UserAccountFactory(email=ADDRESS, num_addresses=0)
    return UserSubscriptionFactory(user=user, topic=topic, **fields)


def _ref(subscription) -> TopicSubscription:
    return TopicSubscription(subscription.uuid, subscription.topic_id)


def _token(subscription) -> str:
    """The token of the campaign mail sent for *subscription*."""
    return optout.make_token(
        subscription.recipient_email, CAMPAIGN, subscription=_ref(subscription)
    )


def _post(token: str, name: str = "email-unsubscribe"):
    response = APIClient().post(reverse(name, kwargs={"token": token}))
    assert response.status_code == status.HTTP_200_OK
    return response


def _statuses(*subscriptions) -> list[str]:
    for each in subscriptions:
        each.refresh_from_db()
    return [each.status for each in subscriptions]


def test_the_header_link_of_a_sent_mail_ends_that_topic_only(types):
    campaign, _offer = types
    news = _guest(SubscriptionTopicFactory())
    sales = _guest(SubscriptionTopicFactory())
    headers = build_headers(
        campaign, Recipient(ADDRESS, "en", subscription=_ref(news))
    )
    url = headers["List-Unsubscribe"].rsplit("<", 1)[1].rstrip(">")

    _post(url.rsplit("/", 1)[1])

    assert _statuses(news, sales) == [Status.UNSUBSCRIBED, Status.ACTIVE]
    assert not EmailOptOut.objects.exists()


def test_repeating_it_changes_nothing(types):
    news = _guest(SubscriptionTopicFactory())
    token = _token(news)

    _post(token)
    news.refresh_from_db()
    first = news.unsubscribed_at
    _post(token)

    news.refresh_from_db()
    assert (news.status, news.unsubscribed_at) == (Status.UNSUBSCRIBED, first)


def test_one_click_ends_the_guest_and_the_account_row_of_a_mailbox(types):
    topic = SubscriptionTopicFactory()
    guest = _guest(topic)
    account = _account(topic)
    other = _guest(topic, email="someone-else@example.test")

    _post(_token(guest))

    assert _statuses(guest, account, other) == [
        Status.UNSUBSCRIBED,
        Status.UNSUBSCRIBED,
        Status.ACTIVE,
    ]


def test_it_ends_the_accounts_row_after_the_account_changed_address(types):
    account = _account(SubscriptionTopicFactory())
    token = _token(account)
    account.user.email = "new@example.test"
    account.user.save(update_fields=["email"])

    _post(token)

    assert _statuses(account) == [Status.UNSUBSCRIBED]


def test_the_link_still_works_after_its_row_was_merged_away(types):
    topic = SubscriptionTopicFactory()
    account = _account(topic)
    guest = _guest(topic)
    token = _token(guest)
    claim_guest_subscriptions(account.user, ADDRESS)
    assert not UserSubscription.objects.filter(pk=guest.pk).exists()

    _post(token)

    assert _statuses(account) == [Status.UNSUBSCRIBED]


def test_a_subscription_that_is_gone_answers_200(types):
    news = _guest(SubscriptionTopicFactory())
    token = _token(news)
    other = _guest(news.topic, email="someone-else@example.test")
    news.delete()

    _post(token)

    assert _statuses(other) == [Status.ACTIVE]


def test_a_pending_row_ends_too_and_its_confirmation_link_dies(types):
    news = _guest(SubscriptionTopicFactory())
    token = _token(news)
    news.arm_confirmation()
    news.save()
    confirmation = news.confirmation_token

    _post(token)

    news.refresh_from_db()
    assert news.status == Status.UNSUBSCRIBED
    assert news.confirm(confirmation, ip=None) == "invalid"


def test_the_token_of_a_test_send_ends_nothing(types):
    news = _guest(SubscriptionTopicFactory())

    _post(optout.make_token(ADDRESS, CAMPAIGN))

    assert _statuses(news) == [Status.ACTIVE]
    assert not EmailOptOut.objects.exists()


def test_a_topic_type_takes_no_opt_out_of_its_own(types):
    with pytest.raises(ValueError, match="takes no opt-out"):
        optout.opt_out(ADDRESS, CAMPAIGN, source=EmailOptOut.Source.LINK)

    assert not EmailOptOut.objects.exists()


def test_a_topic_type_is_no_switch_of_the_account_page(types):
    assert [each.key for each in offered_types()] == [OFFER]


def test_a_topic_mail_needs_its_subscription(types):
    campaign, _offer = types

    with pytest.raises(ValueError, match="must name the subscription"):
        deliver_to(campaign, probe_object(), Recipient(ADDRESS, "en"))


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": Kind.TRANSACTIONAL},
        {"kind": Kind.MARKETING, "basis": MarketingBasis.EXISTING_CUSTOMER},
        {"kind": Kind.MARKETING, "audience": Audience.STORE_STAFF},
    ],
)
def test_only_consented_customer_marketing_is_sent_by_topic(fields):
    with pytest.raises(ImproperlyConfigured, match="sent by topic"):
        probe(by_topic=True, **fields)


@pytest.mark.parametrize("name", ["topic", "offer"])
def test_stop_all_ends_every_subscription_of_the_mailbox(types, name):
    news = _guest(SubscriptionTopicFactory())
    account = _account(SubscriptionTopicFactory())
    other = _guest(news.topic, email="someone-else@example.test")
    pending = _guest(SubscriptionTopicFactory(), status=Status.PENDING)
    token = (
        _token(news) if name == "topic" else optout.make_token(ADDRESS, OFFER)
    )

    _post(token, "email-unsubscribe-all")

    assert _statuses(news, account, other, pending) == [
        Status.UNSUBSCRIBED,
        Status.UNSUBSCRIBED,
        Status.ACTIVE,
        Status.UNSUBSCRIBED,
    ]
    assert EmailOptOut.objects.get().type_key == EVERY_MARKETING_TYPE


def test_stop_all_finds_the_rows_of_an_account_made_after_the_mail(types):
    token = optout.make_token(ADDRESS, OFFER)
    account = _account(SubscriptionTopicFactory())
    assert optout.read_token(token).account_pk is None

    _post(token, "email-unsubscribe-all")

    assert _statuses(account) == [Status.UNSUBSCRIBED]


def test_stop_all_ends_the_mails_own_row_after_it_changed_address(types):
    guest = _guest(SubscriptionTopicFactory())
    token = _token(guest)
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    claim_guest_subscriptions(user, ADDRESS)
    user.email = "new@example.test"
    user.save(update_fields=["email"])
    assert optout.read_token(token).account_pk is None

    _post(token, "email-unsubscribe-all")

    assert _statuses(guest) == [Status.UNSUBSCRIBED]


def test_stop_all_ends_the_accounts_rows_after_it_changed_address(types):
    account = _account(SubscriptionTopicFactory())
    token = optout.make_token(ADDRESS, OFFER)
    account.user.email = "new@example.test"
    account.user.save(update_fields=["email"])

    _post(token, "email-unsubscribe-all")

    assert _statuses(account) == [Status.UNSUBSCRIBED]


def test_a_topic_link_ends_the_accounts_row_after_merge_and_new_address(
    types,
):
    topic = SubscriptionTopicFactory()
    account = _account(topic)
    guest = _guest(topic)
    # The mail went to the guest row, of an address an account already had.
    token = _token(guest)
    claim_guest_subscriptions(account.user, ADDRESS)
    account.user.email = "new@example.test"
    account.user.save(update_fields=["email"])

    _post(token)

    assert _statuses(account) == [Status.UNSUBSCRIBED]
