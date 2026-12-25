"""Two workers with the same run of a campaign, each on its own connection."""

from __future__ import annotations

import threading
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from newsletter import delivery
from newsletter import sending as campaign_sending
from newsletter.batches import Batch
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.sending import pause
from tests.integration.newsletter.conftest import (
    campaign_of,
    outcomes,
    started,
    subscriber,
)
from tests.utils.concurrency import in_thread, wait_for_a_blocked_backend
from tests.utils.staff import bind_store_tenant

pytestmark = pytest.mark.django_db(transaction=True)

WAIT = 10


def test_the_second_waits_and_sends_nothing(topic, sender, store):
    for name in ("ada", "bob"):
        subscriber(topic, f"{name}@example.test")
    campaign = started(topic, sender)
    sending, release = threading.Event(), threading.Event()
    posted: list[int] = []
    did: list[str] = []

    def held(email_type, messages, *, key) -> bool:
        posted.append(len(messages))
        sending.set()
        assert release.wait(WAIT)
        return True

    def worker() -> None:
        bind_store_tenant(store)
        did.append(delivery.run(campaign.pk, 1))

    failures: list[BaseException] = []
    with (
        patch("newsletter.delivery.send_batch", held),
        patch("emails.transport.batch_limit", lambda: 100),
    ):
        first = in_thread(worker, failures)
        assert sending.wait(WAIT)
        second = in_thread(worker, failures)
        wait_for_a_blocked_backend(WAIT)
        release.set()
        first.finish(WAIT)
        second.finish(WAIT)

    assert not failures, failures
    assert posted == [2]
    assert sorted(did) == ["batch sent", "stale"]
    connection.ensure_connection()
    assert set(outcomes(campaign).values()) == {"SENT"}


def test_a_pause_waits_for_a_request_that_is_leaving(topic, sender, store):
    """Once Pause said that it stopped, no request it did not find leaves."""
    subscriber(topic, "ada@example.test")
    campaign = started(topic, sender)
    leaving, release = threading.Event(), threading.Event()
    order: list[str] = []
    attempt = Batch.attempt

    def held(batch, now) -> None:
        leaving.set()
        assert release.wait(WAIT)
        attempt(batch, now)
        order.append("left")

    def worker() -> None:
        bind_store_tenant(store)
        delivery.run(campaign.pk, 1)

    def staff() -> None:
        bind_store_tenant(store)
        pause(campaign.pk)
        order.append("paused")

    failures: list[BaseException] = []
    with (
        patch.object(Batch, "attempt", held),
        patch("newsletter.delivery.send_batch", return_value=True),
        patch("emails.transport.batch_limit", lambda: 100),
    ):
        first = in_thread(worker, failures)
        assert leaving.wait(WAIT)
        second = in_thread(staff, failures)
        try:
            wait_for_a_blocked_backend(WAIT)
        finally:
            release.set()
            first.finish(WAIT)
            second.finish(WAIT)

    assert not failures, failures
    assert order == ["left", "paused"]
    campaign.refresh_from_db()
    assert campaign.status == "PAUSED"
    assert set(outcomes(campaign).values()) == {"SENT"}


def test_two_starts_of_a_scheduled_campaign_send_it_once(
    topic, sender, store, queued
):
    """Two sweeps queued it, or one message came twice."""
    for name in ("ada", "bob"):
        subscriber(topic, f"{name}@example.test")
    campaign = campaign_of(topic)
    campaign_sending.schedule(
        campaign.pk,
        staff=sender,
        seen=campaign.updated_at,
        when=timezone.now() + timedelta(minutes=10),
    )
    NewsletterCampaign.objects.filter(pk=campaign.pk).update(
        scheduled_for=timezone.now() - timedelta(minutes=1)
    )
    starting, release = threading.Event(), threading.Event()
    did: list[str] = []
    launch = campaign_sending._launch

    def held(*args) -> None:
        starting.set()
        assert release.wait(WAIT)
        launch(*args)

    def worker() -> None:
        bind_store_tenant(store)
        did.append(campaign_sending.start_scheduled(campaign.pk))

    failures: list[BaseException] = []
    with patch("newsletter.sending._launch", held):
        first = in_thread(worker, failures)
        assert starting.wait(WAIT), failures
        second = in_thread(worker, failures)
        try:
            assert second.blocked_within(WAIT)
        finally:
            release.set()
            first.finish(WAIT)
            second.finish(WAIT)

    assert not failures, failures
    assert sorted(did) == ["not due", "started"]
    campaign.refresh_from_db()
    assert (campaign.status, campaign.step) == ("SENDING", 1)
    assert CampaignRecipient.objects.filter(campaign=campaign).count() == 2
    assert queued == [([campaign.pk, 1], 0)]
