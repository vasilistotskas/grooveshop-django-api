"""A campaign's way from draft to sent, and who may move it."""

from __future__ import annotations

import pytest
from django.utils import timezone

from emails.models import EmailSwitch
from newsletter import batches, sending
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.sending import Refusal, SendRefused
from tests.integration.newsletter.conftest import (
    campaign_of,
    outcomes,
    shown_product,
    started,
    subscriber,
)
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

ADA, BOB = "ada@example.test", "bob@example.test"


@pytest.fixture
def readers(topic):
    return [subscriber(topic, ADA), subscriber(topic, BOB, language="en")]


def _refused(call, *args, **kwargs) -> Refusal:
    with pytest.raises(SendRefused) as refused:
        call(*args, **kwargs)
    return refused.value.refusal


def _start(campaign, staff):
    return sending.start(campaign.pk, staff=staff, seen=campaign.updated_at)


def test_send_writes_down_who_gets_it(topic, sender, readers):
    campaign = started(topic, sender)

    campaign.refresh_from_db()
    assert campaign.status == "SENDING"
    assert campaign.sent_by_id == sender.pk
    assert campaign.started_at is not None
    assert campaign.next_batch_at <= timezone.now()
    assert campaign.step == 1
    assert list(
        campaign.recipients.values_list(
            "subscription_id", "language", "status", "batch", "attempted_at"
        )
    ) == [
        (readers[0].pk, "el", "PENDING", None, None),
        (readers[1].pk, "en", "PENDING", None, None),
    ]


def test_a_language_without_text_gets_the_stores_own(topic, sender, readers):
    campaign = started(topic, sender, languages=("el",))

    assert set(campaign.recipients.values_list("language", flat=True)) == {"el"}


def test_who_subscribes_after_send_is_not_in_it(topic, sender, readers):
    campaign = started(topic, sender)
    subscriber(topic, "late@example.test")

    assert campaign.recipients.count() == 2


def test_an_edit_since_the_page_was_shown_refuses_send(topic, sender, readers):
    campaign = campaign_of(topic)
    seen = campaign.updated_at
    campaign.name = "Other"
    campaign.save()

    assert (
        _refused(sending.start, campaign.pk, staff=sender, seen=seen)
        == Refusal.CHANGED
    )
    assert not CampaignRecipient.objects.exists()


def test_send_twice_writes_one_list(topic, sender, readers):
    campaign = started(topic, sender)
    campaign.refresh_from_db()

    assert _refused(_start, campaign, sender) == Refusal.WRONG_STATUS
    assert campaign.recipients.count() == 2


def test_a_campaign_with_something_missing_is_refused(topic, sender, readers):
    campaign = campaign_of(topic, languages=("en",))

    assert _refused(_start, campaign, sender) == Refusal.NOT_READY


def test_a_store_without_a_domain_cannot_send(topic, sender, store, readers):
    store.from_email_verified = False
    store.save()

    assert _refused(_start, campaign_of(topic), sender) == Refusal.NOT_READY


def test_a_topic_nobody_confirmed_is_refused(topic, sender):
    assert _refused(_start, campaign_of(topic), sender) == Refusal.NO_READERS


def test_one_campaign_at_a_time(topic, sender, readers):
    first = started(topic, sender)
    second = campaign_of(topic, name="Second")

    assert _refused(_start, second, sender) == Refusal.ANOTHER_SENDING
    assert second.recipients.count() == 0

    sending.pause(first.pk)
    _start(second, sender)
    assert _refused(sending.resume, first.pk) == Refusal.ANOTHER_SENDING


def test_pause_and_continue(topic, sender, readers):
    campaign = started(topic, sender)

    paused = sending.pause(campaign.pk)
    assert (paused.status, paused.pause_reason, paused.next_batch_at) == (
        "PAUSED",
        "STAFF",
        None,
    )
    assert _refused(sending.pause, campaign.pk) == Refusal.WRONG_STATUS

    resumed = sending.resume(campaign.pk)
    assert (resumed.status, resumed.pause_reason, resumed.step) == (
        "SENDING",
        "",
        2,
    )
    assert _refused(sending.resume, campaign.pk) == Refusal.WRONG_STATUS


def test_a_run_that_ends_after_a_pause_starts_no_next_one(
    topic, sender, readers
):
    run = started(topic, sender)
    sending.pause(run.pk)

    assert sending.advance(run, timezone.now()) is False

    sending.resume(run.pk)
    # Continue began a run of its own.
    assert sending.advance(run, timezone.now()) is False


def _suspended(store, topic):
    store.suspended_at = timezone.now()
    store.save()


def _feature_off(store, topic):
    switch_store_settings(NEWSLETTER_ENABLED=False)


def _domain_lost(store, topic):
    store.from_email_verified = False
    store.save()


def _topic_off(store, topic):
    topic.is_active = False
    topic.save()


def _topic_moved(store, topic):
    type(topic).objects.filter(pk=topic.pk).update(category="OTHER")


@pytest.mark.parametrize(
    ("stop", "reason"),
    [
        (_suspended, "STORE_SUSPENDED"),
        (_feature_off, "SWITCHED_OFF"),
        (_domain_lost, "NO_DOMAIN"),
        (_topic_off, "TOPIC_CLOSED"),
        (_topic_moved, "TOPIC_CLOSED"),
    ],
)
def test_what_keeps_the_store_from_sending(
    topic, sender, store, readers, stop, reason
):
    campaign = started(topic, sender)
    assert sending.obstacle(campaign) is None

    stop(store, topic)
    campaign = NewsletterCampaign.objects.get(pk=campaign.pk)

    assert sending.obstacle(campaign) == reason
    assert sending.pause_for(campaign.pk, reason) is True
    assert _refused(sending.resume, campaign.pk) == Refusal.CANNOT_SEND


def test_the_switched_off_email_stops_it(topic, sender, store, readers):
    campaign = started(topic, sender)
    EmailSwitch.objects.create(type_key="newsletter.campaign")
    store.refresh_from_db()  # as the next task reads it

    assert sending.obstacle(campaign) == "SWITCHED_OFF"


def test_a_campaign_is_sent_once_nobody_waits(topic, sender, readers):
    campaign = started(topic, sender)
    assert sending.finish(campaign.pk) is False

    batch = batches.next_batch(campaign, 100)
    batch.consult()
    batch.taken(timezone.now())

    assert sending.finish(campaign.pk) is True
    campaign.refresh_from_db()
    assert (campaign.status, campaign.next_batch_at) == ("SENT", None)
    assert campaign.finished_at is not None
    assert _refused(sending.cancel, campaign.pk) == Refusal.WRONG_STATUS


def test_cancel_settles_who_waits_once_the_sender_is_done(
    topic, sender, readers
):
    campaign = started(topic, sender)
    batch = batches.next_batch(campaign, 1)
    batch.consult()
    batch.attempt(timezone.now())

    sending.cancel(campaign.pk)
    assert outcomes(campaign) == {ADA: "PENDING", BOB: "PENDING"}

    assert sending.finish(campaign.pk) is True
    assert outcomes(campaign) == {ADA: "UNKNOWN", BOB: "SKIPPED:CANCELLED"}
    campaign.refresh_from_db()
    assert campaign.status == "CANCELLED"
    assert sending.finish(campaign.pk) is False


def test_a_paused_campaign_is_not_finished(topic, sender, readers):
    campaign = started(topic, sender)
    sending.pause(campaign.pk)

    assert sending.finish(campaign.pk) is False


def test_duplicate_makes_a_draft_with_the_same_words(topic, sender, readers):
    source = campaign_of(topic, button_url="https://shop.example/new")
    products = [shown_product(source, pk).pk for pk in (901, 902)]
    _start(source, sender)
    source = NewsletterCampaign.objects.get(pk=source.pk)

    copy = sending.duplicate(source, staff=sender)

    copy = NewsletterCampaign.objects.get(pk=copy.pk)
    assert copy.pk != source.pk and copy.uuid != source.uuid
    assert (copy.status, copy.step, copy.sent_by_id) == ("DRAFT", 0, None)
    assert (copy.name, copy.topic_id, copy.button_url, copy.created_by_id) == (
        source.name,
        topic.pk,
        "https://shop.example/new",
        sender.pk,
    )
    assert list(
        copy.translations.order_by("language_code").values_list(
            "language_code", "subject", "preheader", "body", "button_label"
        )
    ) == list(
        source.translations.order_by("language_code").values_list(
            "language_code", "subject", "preheader", "body", "button_label"
        )
    )
    assert (
        list(
            copy.campaign_products.order_by("sort_order").values_list(
                "product_id", flat=True
            )
        )
        == products
    )
    assert copy.recipients.count() == 0
