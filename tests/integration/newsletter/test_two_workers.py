"""Two workers with the same run of a campaign, each on its own connection."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from django.db import connection

from newsletter import delivery
from newsletter.batches import Batch
from newsletter.sending import pause
from tests.integration.newsletter.conftest import (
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
