"""Two things at once that end, change or renew a customer's logins: each waits
for the other, neither answers 500, and what ended stays ended.

Each request runs on a connection of its own, and the test client raises what
would be a 500. The helpers are those of ``test_ended_login_token``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from allauth.usersessions.adapter import get_adapter
from allauth.usersessions.models import UserSession
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from knox.auth import TokenAuthentication
from knox.models import get_token_model
from rest_framework import status

from core.session_store import SessionStore
from settings.security import SESSION_ENGINE
from tests.integration.user.test_ended_login_token import (
    ENDED,
    LIVE,
    WAIT,
    Login,
    _account,
    _call,
    _digests,
    _end,
    _mailed_code,
    _sign_in,
    _sign_out,
    _token_status,
    _works,
)
from tests.utils.concurrency import in_thread
from user.adapter import UserSessionsAdapter
from user.models.account import UserAccount
from user.services import logins

pytestmark = pytest.mark.django_db

AuthToken = get_token_model()


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    cache.clear()


@pytest.fixture
def account() -> UserAccount:
    return _account()


def _at_once(*calls: Callable[[], int]) -> list[int]:
    """The answers of *calls*, started together."""
    failures: list[BaseException] = []
    answers: list[int] = []
    workers = [
        in_thread(lambda call=call: answers.append(call()), failures)
        for call in calls
    ]
    for worker in workers:
        worker.finish(WAIT)
    assert failures == []
    return answers


@contextmanager
def _meeting(target, name: str):
    """Have the first two calls of ``target.name`` wait for each other."""
    barrier = threading.Barrier(2)
    real = getattr(target, name)
    arrived: list[None] = []

    def meet(*args, **kwargs):
        arrived.append(None)
        if len(arrived) <= 2:
            barrier.wait(WAIT)
        return real(*args, **kwargs)

    with patch.object(target, name, meet):
        yield


@pytest.mark.django_db(transaction=True)
def test_two_sessions_that_end_each_other():
    account = _account()
    first, second, third = (_sign_in(account) for _ in range(3))

    with _meeting(UserSessionsAdapter, "end_sessions"):
        answers = _at_once(
            lambda: _end(first, second).status_code,
            lambda: _end(second, first).status_code,
        )

    assert len(answers) == 2
    assert _works(account, first) == ENDED
    assert _works(account, second) == ENDED
    assert _works(account, third) == LIVE


@pytest.mark.django_db(transaction=True)
def test_two_sessions_that_both_end_all():
    account = _account()
    first, second = _sign_in(account), _sign_in(account)

    with _meeting(UserSessionsAdapter, "end_sessions"):
        answers = _at_once(
            lambda: _end(first, first, second).status_code,
            lambda: _end(second, second, first).status_code,
        )

    assert answers == [status.HTTP_401_UNAUTHORIZED] * 2
    assert _works(account, first) == ENDED
    assert _works(account, second) == ENDED


@pytest.mark.django_db(transaction=True)
def test_an_ending_waits_for_the_account_before_it_holds_anything():
    """An email change holds the account's row and goes on to the tokens and
    the sessions: an ending that took those first would never end."""
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    failures: list[BaseException] = []

    with transaction.atomic():
        UserAccount.objects.select_for_update(no_key=True).get(pk=account.pk)
        ending = in_thread(lambda: _end(own, other), failures)
        assert ending.blocked_within(WAIT), failures
        # What it is to end is free: a lock held on either raises here.
        for rows in (
            AuthToken.objects.filter(digest=other.digest),
            Session.objects.filter(session_key=other.session),
            UserSession.objects.filter(session_key=other.session),
        ):
            assert len(rows.select_for_update(nowait=True)) == 1
    ending.finish(WAIT)

    assert failures == []
    assert _works(account, other) == ENDED
    assert _works(account, own) == LIVE


@pytest.mark.django_db(transaction=True)
def test_an_ending_takes_the_tokens_before_the_sessions():
    """As a sign-out does, which holds its token when it goes on to its
    session: an ending that held the session by then would never end."""
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    failures: list[BaseException] = []

    with transaction.atomic():
        list(AuthToken.objects.select_for_update().filter(digest=other.digest))
        ending = in_thread(lambda: _end(own, other), failures)
        assert ending.blocked_within(WAIT), failures
        session = Session.objects.filter(session_key=other.session)
        assert len(session.select_for_update(nowait=True)) == 1
    ending.finish(WAIT)

    assert failures == []
    assert _works(account, other) == ENDED


def test_a_session_that_has_a_new_key_by_now_ends_with_its_token(account):
    """The sessions to end were read before."""
    own, other = _sign_in(account), _sign_in(account)
    to_end = list(UserSession.objects.filter(session_key=other.session))
    session = SessionStore(other.session)
    assert session.get(SESSION_KEY) == str(account.pk)
    session.cycle_key()

    get_adapter().end_sessions(to_end)

    assert not Session.objects.filter(session_key=session.session_key).exists()
    assert _digests(account) == {own.digest}


@pytest.mark.django_db(transaction=True)
def test_a_session_ended_while_it_gets_a_new_key_ends_under_it():
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    failures: list[BaseException] = []
    session = SessionStore(other.session)

    with transaction.atomic():
        session.cycle_key()
        ending = in_thread(lambda: _end(own, other), failures)
        assert ending.blocked_within(WAIT), failures
    ending.finish(WAIT)

    assert failures == []
    assert session.session_key is not None
    assert session.session_key != other.session
    assert _works(account, Login(session.session_key, other.api)) == ENDED
    assert not Session.objects.filter(session_key=session.session_key).exists()
    assert _digests(account) == {own.digest}


@pytest.mark.django_db(transaction=True)
def test_a_session_ended_from_another_while_it_signs_out():
    account = _account()
    own, leaving = _sign_in(account), _sign_in(account)

    with _meeting(logins, "clear_up"):
        answers = _at_once(
            lambda: _end(own, leaving).status_code,
            lambda: (
                _call(
                    "delete", "/auth/session", session=leaving.session
                ).status_code
            ),
        )

    assert sorted(answers) == [
        status.HTTP_200_OK,
        status.HTTP_401_UNAUTHORIZED,
    ]
    assert _works(account, own) == LIVE
    assert _works(account, leaving) == ENDED


def _code_for_a_new_address(login: Login) -> str:
    mail.outbox.clear()
    asked = _call(
        "post", "/account/email", {"email": "new@example.com"}, login.session
    )
    assert asked.status_code == status.HTTP_200_OK
    return _mailed_code()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("who", ["another session", "its own session"])
def test_an_email_change_while_a_session_signs_out(who):
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    code = _code_for_a_new_address(own)
    leaving = other if who == "another session" else own

    with _meeting(logins, "clear_up"):
        answers = _at_once(
            lambda: (
                _call(
                    "post", "/auth/email/verify", {"key": code}, own.session
                ).status_code
            ),
            lambda: (
                _call(
                    "delete", "/auth/session", session=leaving.session
                ).status_code
            ),
        )

    assert len(answers) == 2
    assert all(answer < 500 for answer in answers), answers
    assert _works(account, leaving) == ENDED


@pytest.mark.django_db(transaction=True)
def test_an_email_change_while_another_session_ends_all():
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    code = _code_for_a_new_address(own)

    with _meeting(UserSessionsAdapter, "end_sessions"):
        answers = _at_once(
            lambda: (
                _call(
                    "post", "/auth/email/verify", {"key": code}, own.session
                ).status_code
            ),
            lambda: _end(other, own, other).status_code,
        )

    assert all(answer < 500 for answer in answers), answers
    assert _works(account, other) == ENDED


@pytest.mark.django_db(transaction=True)
def test_a_token_renewed_while_its_login_ends_is_refused():
    account = _account()
    own = _sign_in(account)
    # Near its end, so this request renews it.
    AuthToken.objects.filter(digest=own.digest).update(
        expiry=timezone.now() + timedelta(hours=1)
    )
    renew = TokenAuthentication.renew_token

    def once_signed_out(authentication, auth_token):
        _at_once(lambda: _sign_out(own) or 0)
        renew(authentication, auth_token)

    with patch.object(TokenAuthentication, "renew_token", once_signed_out):
        answer = _token_status(account, own)

    assert answer == status.HTTP_401_UNAUTHORIZED
