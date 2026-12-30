"""Accounts that register devices at once, on connections of their own."""

from __future__ import annotations

import threading
from functools import partial
from unittest.mock import patch

import pytest
from allauth.usersessions.adapter import get_adapter
from allauth.usersessions.models import UserSession
from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models.functions import Coalesce
from django_tenants.utils import schema_context
from knox.models import get_token_model

from core.session_store import SessionStore
from notification import devices
from notification.models.push import PushSubscription
from settings.security import SESSION_ENGINE
from tests.utils.concurrency import in_thread
from tests.utils.push import ENDPOINT, Browser
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
from user.services import logins

pytestmark = pytest.mark.django_db(transaction=True)

WAIT_SECONDS = 30


def _register(account, endpoint=ENDPOINT):
    Browser().register(account, endpoint=endpoint)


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


@pytest.mark.parametrize(
    "ending",
    [logins.end_app_access, lambda user: logins.end_other_logins(None, user)],
    ids=["app_access", "other_logins"],
)
def test_ending_a_login_waits_for_a_registration_and_removes_it(ending):
    account = UserAccountFactory(num_addresses=0)

    _while_one_registration_is_uncommitted(
        lambda: _register(account),
        lambda: ending(account),
    )

    assert not PushSubscription.objects.exists()
    assert not get_token_model().objects.filter(user=account).exists()


def test_an_ending_while_the_session_gets_a_new_key_removes_its_device(
    settings,
):
    """Both go on: a key change holds the session's row and goes on to the
    device, so an ending must not hold the device while it waits for the
    row."""
    settings.SESSION_ENGINE = SESSION_ENGINE
    # Named, because ``public`` has no devices: its tables are public's here.
    store = store_tenant("webpush").schema_name
    account = UserAccountFactory(num_addresses=0)
    with schema_context(store):
        former = Browser().register(account).session_key
    listed = UserSession.objects.create(
        user=account, session_key=former, ip="127.0.0.1", user_agent="Firefox"
    )
    holds_the_row, go_on = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def change_the_key():
        with schema_context(store), transaction.atomic():
            Session.objects.select_for_update().get(session_key=former)
            holds_the_row.set()
            assert go_on.wait(WAIT_SECONDS)
            SessionStore(former).cycle_key()

    def end():
        with schema_context(store):
            get_adapter().end_sessions([listed])

    changing = in_thread(change_the_key, failures)
    try:
        assert holds_the_row.wait(WAIT_SECONDS), failures
        ending = in_thread(end, failures)
        waited = ending.blocked_within(WAIT_SECONDS)
    finally:
        go_on.set()
    changing.finish(WAIT_SECONDS)
    ending.finish(WAIT_SECONDS)

    assert failures == []
    assert waited
    assert not PushSubscription.objects.exists()
    assert not Session.objects.exists()


def test_two_full_accounts_take_each_others_oldest_device_at_once(settings):
    settings.PUSH_DEVICES_PER_ACCOUNT = 1
    first, second = UserAccountFactory.create_batch(2, num_addresses=0)
    _register(first, ENDPOINT + "1")
    _register(second, ENDPOINT + "2")
    # Each holds the row it took over before either trims its devices.
    both_took_one_over = threading.Barrier(2, timeout=WAIT_SECONDS)
    failures: list[BaseException] = []

    def trimming(*args):
        both_took_one_over.wait()
        return Coalesce(*args)

    with patch.object(devices, "Coalesce", side_effect=trimming):
        workers = [
            in_thread(partial(_register, account, endpoint), failures)
            for account, endpoint in (
                (first, ENDPOINT + "2"),
                (second, ENDPOINT + "1"),
            )
        ]
        for worker in workers:
            worker.finish(WAIT_SECONDS * 2)

    assert failures == []
    assert sorted(
        PushSubscription.objects.values_list("account", "endpoint")
    ) == sorted([(first.pk, ENDPOINT + "2"), (second.pk, ENDPOINT + "1")])
