"""Two workers with the same run of a campaign, each on its own connection."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from django.db import connection

from newsletter import delivery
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
