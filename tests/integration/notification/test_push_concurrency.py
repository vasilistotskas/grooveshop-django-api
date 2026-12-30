"""Accounts that register devices at once, on connections of their own."""

from __future__ import annotations

import threading

import pytest
from django.db import transaction

from notification.devices import subscribe
from notification.models.push import PushSubscription
from tests.utils.concurrency import in_thread
from tests.utils.push import ENDPOINT, Browser
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

WAIT_SECONDS = 30


def _register(account, endpoint=ENDPOINT):
    subscribe(
        account,
        endpoint=endpoint,
        keys=Browser().keys,
        language="en",
        family="Firefox",
    )


def _while_one_registration_is_uncommitted(first, *others):
    """Run *first* and hold its transaction open until each of *others*
    waits on it, then let them all finish."""
    held, release = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def hold():
        with transaction.atomic():
            first()
            held.set()
            assert release.wait(WAIT_SECONDS)

    holder = in_thread(hold, failures)
    try:
        assert held.wait(WAIT_SECONDS), failures
        waiting = [in_thread(call, failures) for call in others]
        blocked = [worker.blocked_within(WAIT_SECONDS) for worker in waiting]
    finally:
        release.set()
    for worker in [holder, *waiting]:
        worker.finish(WAIT_SECONDS)
    assert failures == []
    assert blocked == [True] * len(others)


def test_three_accounts_take_one_endpoint_over_at_once():
    owner, first, *others = UserAccountFactory.create_batch(4, num_addresses=0)
    _register(owner)

    _while_one_registration_is_uncommitted(
        lambda: _register(first),
        *(lambda account=account: _register(account) for account in others),
    )

    [device] = PushSubscription.objects.all()
    assert device.account_id in {account.pk for account in others}


def test_one_accounts_devices_stay_inside_the_limit_at_once(settings):
    settings.PUSH_DEVICES_PER_ACCOUNT = 1
    account = UserAccountFactory(num_addresses=0)

    _while_one_registration_is_uncommitted(
        lambda: _register(account, ENDPOINT + "1"),
        lambda: _register(account, ENDPOINT + "2"),
    )

    assert PushSubscription.objects.count() == 1
