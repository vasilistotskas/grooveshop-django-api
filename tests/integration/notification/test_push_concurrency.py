"""Accounts that register devices at once, on connections of their own."""

from __future__ import annotations

import threading
from functools import partial
from unittest.mock import patch

import pytest
from allauth.usersessions.models import UserSession
from django.contrib.auth import HASH_SESSION_KEY
from django.db import transaction
from django.db.models.functions import Coalesce
from knox.models import get_token_model

from core.session_store import SessionStore
from notification import devices
from notification.devices import subscribe
from notification.models.push import PushSubscription
from tests.utils.concurrency import in_thread
from tests.utils.push import ENDPOINT, Browser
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


def test_a_session_registration_and_the_end_of_its_session_do_not_deadlock(
    settings,
):
    """Both take the account before the session's row."""
    settings.SESSION_ENGINE = "core.session_store"
    account = UserAccountFactory(num_addresses=0)
    session = SessionStore()
    session[HASH_SESSION_KEY] = account.get_session_auth_hash()
    session.create()
    UserSession.objects.create(
        user=account,
        session_key=session.session_key,
        ip="127.0.0.1",
        user_agent="test",
    )
    at_the_session, go_on = threading.Event(), threading.Event()
    hold_row = SessionStore.hold_row
    failures: list[BaseException] = []
    registered = []

    def hold_row_later(store):
        at_the_session.set()
        assert go_on.wait(WAIT_SECONDS)
        return hold_row(store)

    def register():
        registered.append(
            subscribe(
                account,
                SessionStore(session.session_key),
                endpoint=ENDPOINT,
                keys=Browser().keys,
                language="en",
                family="Firefox",
            )
        )

    def end():
        # As the route that proves a mailbox runs it (``urls._atomic``).
        with transaction.atomic():
            logins.end_other_logins(None, account)

    with patch.object(SessionStore, "hold_row", hold_row_later):
        registration = in_thread(register, failures)
        try:
            assert at_the_session.wait(WAIT_SECONDS), failures
            ending = in_thread(end, failures)
            blocked = ending.blocked_within(WAIT_SECONDS)
        finally:
            go_on.set()
        registration.finish(WAIT_SECONDS)
        ending.finish(WAIT_SECONDS)

    assert failures == []
    assert (blocked, registered) == (True, [True])
    assert not PushSubscription.objects.exists()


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
