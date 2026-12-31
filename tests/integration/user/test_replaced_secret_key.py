"""A customer's login after the platform's secret key was replaced, while the
former one is still accepted (``SECRET_KEY_FALLBACKS``).

Django checks the session against the former key once more and asks for a new
name for it. The name is random and signed with nothing, so it stays
(``core.session_store``), and with it all that names the session: the storefront
keeps what it holds.
"""

from __future__ import annotations

import json
import re
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from allauth.headless.account.views import SessionView
from allauth.usersessions.models import UserSession
from django.conf import settings as django_settings
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from rest_framework import status

from core.session_store import SessionStore
from notification.models import PushSubscription
from settings.security import SESSION_ENGINE
from tests.integration.user.test_ended_login_token import (
    ENDED,
    LIVE,
    WAIT,
    Login,
    _account,
    _call,
    _digests,
    _sign_in,
    _works,
)
from tests.integration.user.test_logins_ending_at_once import _meeting
from tests.utils.concurrency import in_thread
from tests.utils.push import ENDPOINT, Browser
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    cache.clear()


def _replace_the_secret_key(settings) -> None:
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"


def _by_the_app(path: str, login: Login) -> Any:
    return _call("get", path, session=login.session)


def _by_the_browser(login: Login) -> Any:
    """allauth's own page, with the session in a cookie."""
    browser = Client()
    browser.cookies[django_settings.SESSION_COOKIE_NAME] = login.session
    answer = browser.get(reverse("usersessions_list"))
    cookie = answer.cookies.get(django_settings.SESSION_COOKIE_NAME)
    assert cookie is None or cookie.value == login.session
    return answer


#: The first requests of a signed-in customer.
FIRST = {
    path: (lambda login, path=path: _by_the_app(path, login))
    for path in (
        "/auth/session",
        "/auth/sessions",
        "/account/email",
        "/account/providers",
        "/account/authenticators",
    )
} | {"a page": _by_the_browser}


def _brings_no_new_token(answer) -> bool:
    if answer["Content-Type"] != "application/json":
        return True
    meta = answer.json().get("meta") or {}
    return not {"session_token", "access_token"} & meta.keys()


def _device_is_current(login: Login) -> list[bool]:
    listed = Client().post(
        reverse("push-devices"),
        json.dumps({"endpoint": ENDPOINT}),
        content_type="application/json",
        headers={"Authorization": f"Bearer {login.api}"},
    )
    assert listed.status_code == status.HTTP_200_OK
    return [device["current"] for device in listed.json()]


@pytest.mark.parametrize("first", FIRST)
def test_the_login_goes_on_as_it_is(settings, first):
    account = _account()
    login = _sign_in(account)
    switch_store_settings(WEB_PUSH_ENABLED=True)
    subscribed = Client().post(
        reverse("push-subscribe"),
        json.dumps(
            {"endpoint": ENDPOINT, "keys": Browser().keys, "language": "en"}
        ),
        content_type="application/json",
        headers={"Authorization": f"Bearer {login.api}"},
    )
    assert subscribed.status_code == status.HTTP_204_NO_CONTENT
    _replace_the_secret_key(settings)

    answer = FIRST[first](login)

    assert answer.status_code == status.HTTP_200_OK
    assert _brings_no_new_token(answer)
    # What the first request saved is enough without the former key.
    settings.SECRET_KEY_FALLBACKS = []
    cache.clear()
    assert _works(account, login) == LIVE
    assert _device_is_current(login) == [True]
    assert _digests(account) == {login.digest}
    for rows in (Session, UserSession, PushSubscription):
        keys = rows._default_manager.values_list("session_key", flat=True)
        assert list(keys) == [login.session]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["/auth/session", "a page"])
def test_of_two_first_requests_at_once_both_keep_the_login(settings, first):
    account = _account()
    login = _sign_in(account)
    _replace_the_secret_key(settings)
    failures: list[BaseException] = []
    answers: list[Any] = []

    # Both have read the session as it was before either saves it.
    with _meeting(SessionStore, "cycle_key"):
        workers = [
            in_thread(lambda: answers.append(FIRST[first](login)), failures)
            for _ in range(2)
        ]
        for worker in workers:
            worker.finish(WAIT)

    assert failures == []
    assert [answer.status_code for answer in answers] == [
        status.HTTP_200_OK
    ] * 2
    assert all(_brings_no_new_token(answer) for answer in answers)
    settings.SECRET_KEY_FALLBACKS = []
    cache.clear()
    assert _works(account, login) == LIVE
    assert Session.objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("first", "answers"),
    [
        ("/auth/session", status.HTTP_410_GONE),
        # Django's answer to a request whose session went while it ran.
        ("a page", status.HTTP_400_BAD_REQUEST),
    ],
)
def test_a_first_request_brings_no_session_back_that_ended_meanwhile(
    settings, first, answers
):
    """It saves the session it had read, over a row that is gone."""
    account = _account()
    login = _sign_in(account)
    _replace_the_secret_key(settings)
    failures: list[BaseException] = []
    keep = SessionStore.cycle_key

    def then_it_ends(session) -> None:
        keep(session)
        in_thread(
            lambda: SessionStore().delete(login.session), failures
        ).finish(WAIT)

    with patch.object(SessionStore, "cycle_key", then_it_ends):
        answer = FIRST[first](login)

    assert failures == []
    assert answer.status_code == answers
    assert not Session.objects.exists()
    assert _works(account, login) == ENDED


@pytest.mark.django_db(transaction=True)
def test_a_first_request_that_fails_leaves_the_new_hash_to_the_next(settings):
    """It saves the session as its view ends, and nothing of it is kept."""
    account = _account()
    login = _sign_in(account)
    _replace_the_secret_key(settings)
    browser = Client(
        raise_request_exception=False,
        headers={"x-session-token": login.session},
    )
    path = "/_allauth/app/v1/auth/session"

    with patch.object(SessionView, "get", side_effect=RuntimeError):
        failed = browser.get(path)
    following = [browser.get(path).status_code for _ in range(3)]

    assert failed.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert following == [status.HTTP_200_OK] * 3
    settings.SECRET_KEY_FALLBACKS = []
    assert _works(account, login) == LIVE
    cache.clear()
    assert _works(account, login) == LIVE


def test_the_list_of_sessions_touches_no_other_one(settings):
    """Django restores each of them for the list."""
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    rows = Session.objects.filter(session_key=other.session)
    before = rows.values().get()
    _replace_the_secret_key(settings)

    listed = _by_the_app("/auth/sessions", own)

    assert len(listed.json()["data"]) == 2
    assert rows.values().get() == before
    assert _works(account, other) == LIVE


#: What gives a session that signs somebody in a new key, or can.
RENAMES = {
    # Defines them. ``login`` renames a visitor's session alone, ``get_user``
    # is the replaced secret key.
    "django/contrib/auth/__init__.py",
    "django/contrib/sessions/backends/base.py",
    "django/contrib/sessions/backends/signed_cookies.py",
    "core/session_store.py",
    # A staff member's own password, in the admin.
    "django/contrib/auth/admin.py",
    "django/contrib/auth/views.py",
    # A staff member's second factor.
    "admin/staff_mfa.py",
    # Not with ``ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE``: a customer's new password
    # ends the session.
    "allauth/account/internal/flows/password_change.py",
}


def test_nothing_else_gives_a_customers_session_a_new_key():
    """The storefront keeps a customer's session token until they sign in anew.
    Before a line is added here: can a customer's request reach it?"""
    call = re.compile(r"\ba?(cycle_key|update_session_auth_hash)\(")
    roots = [django_settings.SRC_DIR]
    for package in ("django", "allauth", "knox", "rest_framework", "unfold"):
        spec = find_spec(package)
        assert spec is not None
        assert spec.origin is not None
        roots.append(Path(spec.origin).parents[1] / package)

    found = {
        str(file.relative_to(root if root == roots[0] else root.parent))
        for root in map(Path, roots)
        for file in root.rglob("*.py")
        if "tests" not in file.parts and call.search(file.read_text("utf-8"))
    }

    assert found == RENAMES
    assert django_settings.ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE is True
