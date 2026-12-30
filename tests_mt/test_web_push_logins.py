"""A push device belongs to the login that added it.

Over the real endpoints, in a store's schema (``public`` has no table of
devices), on the session engine production runs, with the push service stood
in for. Each ending of a login is met by a notice already queued for two
devices: the one of the login that ended gets nothing, the other one goes on.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import NamedTuple
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.usersessions.models import UserSession
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django_tenants.test.client import TenantClient
from django_tenants.utils import schema_context, tenant_context
from knox.crypto import hash_token
from knox.models import get_token_model

from notification import tasks
from notification.enum import NotificationTypeEnum
from notification.models.push import PushSubscription
from notification.services import create_user_notification
from settings.security import SESSION_ENGINE
from tests.utils.push import ENDPOINT, Browser, push_service
from tests.utils.store_settings import switch_store_settings
from user.models import UserAccount

pytestmark = pytest.mark.django_db

EMAIL = "mt-push-login@example.com"
PASSWORD = secrets.token_urlsafe(16)
BASE = "/_allauth/app/v1"
LEAVING, STAYING = f"{ENDPOINT}/leaving", f"{ENDPOINT}/staying"


class Login(NamedTuple):
    session: str
    api: str


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    cache.clear()
    yield
    # A request through ``TenantClient`` leaves the connection on the
    # store's schema.
    connection.set_schema_to_public()


def _customer(store, email=EMAIL) -> UserAccount:
    with tenant_context(store):
        account = UserAccount.objects.create_user(
            email=email, password=PASSWORD
        )
        EmailAddress.objects.create(
            user=account, email=email, verified=True, primary=True
        )
    return account


@pytest.fixture
def store(mt_tenant):
    with tenant_context(mt_tenant):
        switch_store_settings(
            WEB_PUSH_ENABLED=True, CUSTOMER_ACCOUNTS_ENABLED=True
        )
    return mt_tenant


@pytest.fixture
def account(store):
    return _customer(store)


def _call(store, method, path, body=None, session=None):
    headers = {"x-session-token": session} if session else {}
    return getattr(TenantClient(store, headers=headers), method)(
        f"{BASE}{path}",
        data=json.dumps(body) if body is not None else "",
        content_type="application/json",
    )


def _sign_in(store, email=EMAIL) -> Login:
    response = _call(
        store, "post", "/auth/login", {"email": email, "password": PASSWORD}
    )
    assert response.status_code == 200
    meta = response.json()["meta"]
    return Login(meta["session_token"], meta["access_token"])


def _api(store, login, name, body=None, headers=None, **kwargs):
    return TenantClient(store, headers=headers or {}).post(
        reverse(name, **kwargs),
        json.dumps(body or {}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {login.api}",
    )


def _switch_on(store, login, browser, endpoint) -> None:
    response = _api(
        store,
        login,
        "push-subscribe",
        {"endpoint": endpoint, "keys": browser.keys, "language": "en"},
    )
    assert response.status_code == 204, response.content


class Queued(NamedTuple):
    """A notice whose sends wait on the broker, one per device."""

    store: object
    recipient: str
    devices: list[int]


def _queue_notice(store, account) -> Queued:
    with tenant_context(store):
        row = create_user_notification(
            account,
            notification_type=NotificationTypeEnum.ORDER_CREATED,
            translations={"en": {"title": "Order placed", "message": "Ok"}},
        )
        assert row
        devices = PushSubscription.objects.values_list("pk", flat=True)
        return Queued(store, str(row.uuid), list(devices.order_by("pk")))


def _run(queued) -> list[str]:
    """Run the queued sends; the addresses the push service was given."""
    with push_service(lambda request: (201, {})) as sent:
        for device in queued.devices:
            tasks.send_web_push.apply(
                args=[queued.recipient, device],
                headers={"_schema_name": queued.store.schema_name},
                throw=True,
            )
    connection.set_schema_to_public()
    return sorted(request.url for request, _ in sent)


def _endpoints(store) -> list[str]:
    with tenant_context(store):
        return sorted(
            PushSubscription.objects.values_list("endpoint", flat=True)
        )


@pytest.fixture
def two_devices(store, account):
    """The customer signed in on two browsers, both with notices on."""
    leaving, staying = _sign_in(store), _sign_in(store)
    _switch_on(store, leaving, Browser(), LEAVING)
    _switch_on(store, staying, Browser(), STAYING)
    return leaving, staying


def _sign_out(store, account, leaving, staying):
    response = _call(store, "delete", "/auth/session", session=leaving.session)
    assert response.status_code == 401


def _ended_from_another_device(store, account, leaving, staying):
    with tenant_context(store):
        pk = UserSession.objects.get(session_key=leaving.session).pk
    response = _call(
        store,
        "delete",
        "/auth/sessions",
        {"sessions": [pk]},
        staying.session,
    )
    assert response.status_code == 200


def _mailed(store, path, body, session=None) -> str:
    """The body of the mail the request sends once it has committed."""
    mail.outbox.clear()
    with TestCase.captureOnCommitCallbacks(execute=True):
        asked = _call(store, "post", path, body, session)
    assert asked.status_code == 200, asked.content
    return str(mail.outbox[-1].body)


def _address_changed_on_another_device(store, account, leaving, staying):
    body = _mailed(
        store,
        "/account/email",
        {"email": "mt-push-new@example.com"},
        staying.session,
    )
    code = next(
        part for part in body.split() if part.isdigit() and len(part) == 6
    )
    verified = _call(
        store, "post", "/auth/email/verify", {"key": code}, staying.session
    )
    assert verified.status_code == 200


@pytest.mark.parametrize(
    "ending",
    [
        _sign_out,
        _ended_from_another_device,
        _address_changed_on_another_device,
    ],
)
def test_an_ended_logins_device_gets_nothing_and_the_other_goes_on(
    store, account, two_devices, ending
):
    queued = _queue_notice(store, account)

    ending(store, account, *two_devices)

    # The row goes with the ending, not only at the next send.
    assert _endpoints(store) == [STAYING]
    assert _run(queued) == [STAYING]


def _password_changed(store, account, leaving, staying):
    response = _call(
        store,
        "post",
        "/account/password/change",
        {
            "current_password": PASSWORD,
            "new_password": secrets.token_urlsafe(16),
        },
        staying.session,
    )
    assert response.status_code in {200, 401}, response.content


def _password_reset(store, account, leaving, staying):
    body = _mailed(store, "/auth/password/request", {"email": EMAIL})
    key = re.search(r"/password/reset/key/([\w-]+)", body)
    assert key, body
    done = _call(
        store,
        "post",
        "/auth/password/reset",
        {"key": key[1], "password": secrets.token_urlsafe(16)},
    )
    assert done.status_code in {200, 401}, done.content


def _account_deleted(store, account, leaving, staying):
    confirmed = _call(
        store,
        "post",
        "/auth/reauthenticate",
        {"password": PASSWORD},
        staying.session,
    )
    assert confirmed.status_code == 200, confirmed.content
    # The erasure itself runs on a worker; the devices go before it.
    with patch("user.views.account.dispatch_on_commit"):
        response = _api(
            store,
            staying,
            "user-account-delete-account",
            {"confirmation": "DELETE"},
            # Where allauth keeps that the customer signed in just now.
            headers={"x-session-token": staying.session},
            args=[account.pk],
        )
    assert response.status_code == 202, response.content


@pytest.mark.parametrize(
    "ending", [_password_changed, _password_reset, _account_deleted]
)
def test_an_ending_of_every_login_ends_every_device(
    store, account, two_devices, ending
):
    queued = _queue_notice(store, account)

    ending(store, account, *two_devices)

    assert _endpoints(store) == []
    assert _run(queued) == []


def _session_expired(store, account, leaving):
    with tenant_context(store):
        Session.objects.filter(session_key=leaving.session).update(
            expire_date=timezone.now()
        )


def _session_row_removed(store, account, leaving):
    with tenant_context(store):
        Session.objects.filter(session_key=leaving.session).delete()


@pytest.mark.parametrize("ending", [_session_expired, _session_row_removed])
def test_a_login_that_ended_unannounced_gets_nothing_and_is_swept(
    store, account, two_devices, ending
):
    """Nothing runs when a session expires: the send asks."""
    queued = _queue_notice(store, account)

    ending(store, account, two_devices[0])

    assert _endpoints(store) == [LEAVING, STAYING]
    assert _run(queued) == [STAYING]
    with tenant_context(store):
        assert tasks.purge_stale_push_subscriptions.run() == 1
    assert _endpoints(store) == [STAYING]


def _password_saved(store, account):
    with tenant_context(store):
        account.set_password(secrets.token_urlsafe(16))
        account.save()


def _deactivated_without_a_save(store, account):
    with tenant_context(store):
        UserAccount.objects.filter(pk=account.pk).update(is_active=False)


@pytest.mark.parametrize(
    "ending", [_password_saved, _deactivated_without_a_save]
)
def test_a_login_that_signs_nobody_in_any_more_gets_nothing(
    store, account, two_devices, ending
):
    """The session's row is still there and no signal says anything."""
    queued = _queue_notice(store, account)

    ending(store, account)

    assert _run(queued) == []


def test_a_deactivation_removes_the_devices_at_once(
    store, account, two_devices
):
    queued = _queue_notice(store, account)

    with tenant_context(store):
        account.is_active = False
        account.save()

    assert _endpoints(store) == []
    assert _run(queued) == []


def test_another_customers_devices_are_not_ended(store, account, two_devices):
    other = _customer(store, "mt-push-other@example.com")
    theirs = _sign_in(store, "mt-push-other@example.com")
    _switch_on(store, theirs, Browser(), f"{ENDPOINT}/theirs")

    _password_changed(store, account, *two_devices)

    assert _endpoints(store) == [f"{ENDPOINT}/theirs"]
    assert _run(_queue_notice(store, other)) == [f"{ENDPOINT}/theirs"]


def test_the_same_browser_moves_to_its_new_login(store, account):
    browser = Browser()
    first = _sign_in(store)
    _switch_on(store, first, browser, LEAVING)
    with tenant_context(store):
        device = PushSubscription.objects.get()
    second = _sign_in(store)

    def current(login):
        listed = _api(store, login, "push-devices", {"endpoint": LEAVING})
        return [device["current"] for device in listed.json()]

    # The storefront sends a browser again that the list does not call its
    # login's own.
    assert current(second) == [False]
    assert current(first) == [True]

    _switch_on(store, second, browser, LEAVING)

    assert current(second) == [True]
    with tenant_context(store):
        [moved] = PushSubscription.objects.all()
    assert (moved.pk, moved.session_key) == (device.pk, second.session)
    _sign_out(store, account, first, second)
    assert _run(_queue_notice(store, account)) == [LEAVING]


def _taken_by_the_limit(token) -> None:
    token.delete()


def _ran_out(token) -> None:
    token.update(expiry=timezone.now())


@pytest.mark.parametrize("gone", [_taken_by_the_limit, _ran_out])
def test_a_session_given_another_token_keeps_its_device(
    store, two_devices, account, gone
):
    """The device belongs to the session, not to the token it had."""
    leaving, _ = two_devices
    queued = _queue_notice(store, account)
    with tenant_context(store):
        gone(get_token_model().objects.filter(digest=hash_token(leaving.api)))

    answer = _call(store, "get", "/auth/session", session=leaving.session)
    token = answer.json()["meta"]["access_token"]

    assert token != leaving.api
    listed = _api(
        store,
        Login(leaving.session, token),
        "push-devices",
        {"endpoint": LEAVING},
    )
    assert sorted(device["current"] for device in listed.json()) == [
        False,
        True,
    ]
    assert _endpoints(store) == [LEAVING, STAYING]
    assert _run(queued) == [LEAVING, STAYING]


def test_a_device_follows_its_session_under_a_new_key(
    store, account, two_devices, settings
):
    leaving, _ = two_devices
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"

    # Django gives the session a new key when it is next read.
    read = _call(store, "get", "/auth/session", session=leaving.session)

    moved = read.json()["meta"]["session_token"]
    assert moved != leaving.session
    with tenant_context(store):
        keys = set(
            PushSubscription.objects.values_list("session_key", flat=True)
        )
    assert moved in keys
    assert leaving.session not in keys
    assert _run(_queue_notice(store, account)) == [LEAVING, STAYING]


def test_a_session_login_switches_notices_on_too(store, account):
    """A request signed in by its session cookie, without an API token."""
    client = TenantClient(store)
    with schema_context(store.schema_name):
        client.force_login(account)
        key = client.session.session_key

    response = client.post(
        reverse("push-subscribe"),
        json.dumps(
            {"endpoint": LEAVING, "keys": Browser().keys, "language": "en"}
        ),
        content_type="application/json",
    )

    assert response.status_code == 204, response.content
    with tenant_context(store):
        assert PushSubscription.objects.get().session_key == key
    assert _run(_queue_notice(store, account)) == [LEAVING]
