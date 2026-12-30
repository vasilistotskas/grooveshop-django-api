"""Who is in a campaign's next request, and what each answer to it means."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from emails import optout
from emails.models import EVERY_MARKETING_TYPE, EmailOptOut
from newsletter import batches
from newsletter.models import CampaignRecipient
from tests.integration.newsletter.conftest import (
    outcomes,
    started,
    subscriber,
)
from user.factories import UserAccountFactory
from user.models import UserSubscription
from user.services.subscription_claim import claim_guest_subscriptions

pytestmark = pytest.mark.django_db

ADA, BOB, CY = (f"{name}@example.test" for name in ("ada", "bob", "cy"))


@pytest.fixture
def readers(topic):
    return [subscriber(topic, address) for address in (ADA, BOB, CY)]


@pytest.fixture
def campaign(topic, sender, readers):
    return started(topic, sender)


def _requested(campaign, *, size=100, at=None) -> batches.Batch:
    """The batch as it is the moment its request has left."""
    batch = batches.next_batch(campaign, size)
    assert batch is not None
    batch.consult()
    batch.attempt(at or timezone.now())
    return batch


def _addresses(batch) -> list[str]:
    return [recipient.address for recipient in batch.to.values()]


def test_each_recipient_is_in_one_batch_until_nobody_waits(campaign):
    first = _requested(campaign, size=2)
    first.taken(timezone.now())
    second = _requested(campaign, size=2)
    second.taken(timezone.now())

    assert (_addresses(first), _addresses(second)) == ([ADA, BOB], [CY])
    assert first.key == f"newsletter/{campaign.uuid}/1"
    assert second.key == f"newsletter/{campaign.uuid}/2"
    assert batches.next_batch(campaign, 2) is None
    assert set(outcomes(campaign).values()) == {"SENT"}


def test_the_mail_names_the_subscription_its_unsubscribe_ends(
    campaign, readers
):
    batch = _requested(campaign)

    subscription_uuids = []
    for each in batch.to.values():
        assert each.subscription is not None
        subscription_uuids.append(each.subscription.uuid)
    assert subscription_uuids == [reader.uuid for reader in readers]


def test_an_unsubscribe_between_two_batches_is_honoured(campaign, readers):
    _requested(campaign, size=1).taken(timezone.now())
    readers[1].unsubscribe()
    optout.opt_out(
        CY, EVERY_MARKETING_TYPE, source=EmailOptOut.Source.ONE_CLICK
    )

    batch = batches.next_batch(campaign, 100)
    assert batch is not None
    batch.consult()

    assert batch.to == {}
    assert outcomes(campaign) == {
        ADA: "SENT",
        BOB: "SKIPPED:NOT_SUBSCRIBED",
        CY: "SKIPPED:OPTED_OUT",
    }


def test_an_unsubscribe_while_the_mail_is_built_is_honoured(campaign, readers):
    batch = batches.next_batch(campaign, 100)
    assert batch is not None
    batch.consult()
    readers[1].unsubscribe()
    batch.consult()

    assert _addresses(batch) == [ADA, CY]


def test_a_lost_answer_repeats_the_batch_under_its_key(campaign):
    sent = _requested(campaign, size=2)

    again = batches.next_batch(campaign, 2)
    assert again is not None

    assert again.uncertain
    assert again.key == sent.key
    assert [row.pk for row in again.rows] == [row.pk for row in sent.rows]


def test_the_repeat_was_taken_so_who_left_since_got_nothing(campaign, readers):
    _requested(campaign)
    readers[1].unsubscribe()

    repeat = _requested(campaign)
    repeat.taken(timezone.now())

    assert _addresses(repeat) == [ADA, CY]
    assert outcomes(campaign) == {
        ADA: "SENT",
        BOB: "SKIPPED:NOT_SUBSCRIBED",
        CY: "SENT",
    }


def test_the_first_went_out_so_who_left_since_got_it(campaign, readers):
    _requested(campaign)
    readers[1].unsubscribe()

    _requested(campaign).went_out_before()

    assert outcomes(campaign) == {ADA: "SENT", BOB: "SENT", CY: "SENT"}


def test_a_refused_request_is_made_again_under_a_new_key(campaign):
    refused = _requested(campaign)
    refused.not_taken()

    batch = batches.next_batch(campaign, 100)
    assert batch is not None

    assert not batch.uncertain
    assert [row.pk for row in batch.rows] == [row.pk for row in refused.rows]
    assert (refused.number, batch.number) == (1, 2)


def test_a_refused_repeat_says_nothing_about_the_first(campaign):
    first = timezone.now() - timedelta(hours=1)
    _requested(campaign, at=first)
    _requested(campaign).not_taken()

    batch = batches.next_batch(campaign, 100)
    assert batch is not None

    assert {row.first_attempt_at for row in batch.rows} == {first}
    assert batch.number == 1


def test_a_batch_is_expired_a_day_after_its_first_request(campaign):
    now = timezone.now()
    _requested(campaign, at=now - timedelta(hours=22, minutes=59))
    batch = batches.next_batch(campaign, 100)
    assert batch is not None

    assert not batch.expired(now)
    assert batch.expired(now + timedelta(minutes=1))
    batch.give_up()
    assert set(outcomes(campaign).values()) == {"UNKNOWN"}
    assert batches.next_batch(campaign, 100) is None


def test_an_invalid_batch_is_split_and_only_the_bad_message_fails(campaign):
    assert not _requested(campaign).refused_as_invalid()

    seen = []
    for address in (ADA, BOB, CY):
        batch = _requested(campaign)
        seen.append((batch.number, _addresses(batch)))
        if address == BOB:
            assert batch.refused_as_invalid()
        else:
            batch.taken(timezone.now())

    assert seen == [(2, [ADA]), (3, [BOB]), (4, [CY])]
    assert outcomes(campaign) == {ADA: "SENT", BOB: "FAILED", CY: "SENT"}


def test_an_invalid_repeat_is_not_sent_again(campaign):
    _requested(campaign)

    assert not _requested(campaign).refused_as_invalid()

    assert set(outcomes(campaign).values()) == {"UNKNOWN"}


def test_a_lower_limit_puts_the_rest_of_an_open_batch_back(campaign):
    _requested(campaign).not_taken()

    batch = batches.next_batch(campaign, 1)
    assert batch is not None
    batch.consult()

    assert (batch.number, _addresses(batch)) == (2, [ADA])
    assert CampaignRecipient.objects.filter(batch__isnull=True).count() == 2


def test_an_account_that_changed_its_address_is_mailed_at_the_new_one(
    topic, sender
):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    campaign = started(topic, sender)
    account.email = BOB
    account.save()

    batch = _requested(campaign)

    assert _addresses(batch) == [BOB]
    assert CampaignRecipient.objects.get().address_hash == optout.address_hash(
        BOB
    )


def test_an_address_already_in_the_campaign_gets_one_mail(topic, sender):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    subscriber(topic, BOB)
    campaign = started(topic, sender)
    account.email = BOB
    account.save()

    batch = _requested(campaign)

    assert _addresses(batch) == [BOB]
    assert sorted(
        CampaignRecipient.objects.values_list("status", "skip_reason")
    ) == [("PENDING", ""), ("SKIPPED", "DUPLICATE")]


def test_who_moved_during_a_lost_answer_waits_for_it(topic, sender):
    account = UserAccountFactory(email=ADA)
    subscriber(topic, "", user=account)
    subscriber(topic, CY)
    campaign = started(topic, sender)
    _requested(campaign)
    account.email = BOB
    account.save()

    repeat = _requested(campaign)
    assert _addresses(repeat) == [CY]
    # The first request never arrived: they are mailed at the new address.
    repeat.taken(timezone.now())

    assert _addresses(_requested(campaign)) == [BOB]


def test_a_guests_row_merged_into_the_accounts_is_still_mailed(topic, sender):
    subscriber(topic, ADA)
    campaign = started(topic, sender)
    account = UserAccountFactory(email=ADA)
    own = subscriber(topic, "", user=account)
    claim_guest_subscriptions(account, ADA)
    assert list(UserSubscription.objects.all()) == [own]

    batch = _requested(campaign)

    assert _addresses(batch) == [ADA]


def test_an_erased_subscriber_is_skipped(campaign, readers):
    readers[0].delete()

    batch = _requested(campaign)

    assert _addresses(batch) == [BOB, CY]
    assert CampaignRecipient.objects.get(status="SKIPPED").skip_reason == (
        "NOT_SUBSCRIBED"
    )


def test_a_bounce_before_the_answer_is_recorded_stands(campaign):
    batch = _requested(campaign)
    CampaignRecipient.objects.filter(pk=batch.rows[0].pk).update(
        status="BOUNCED"
    )

    batch.went_out_before()

    assert outcomes(campaign) == {ADA: "BOUNCED", BOB: "SENT", CY: "SENT"}
