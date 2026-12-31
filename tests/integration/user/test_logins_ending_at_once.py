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
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.usersessions.adapter import get_adapter
from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY
from django.contrib.auth import login as sign_in
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from knox.auth import TokenAuthentication
from knox.models import get_token_model
from rest_framework import status

from core.session_store import SessionStore
from settings.security import SESSION_ENGINE
from tests.integration.user.test_ended_login_token import (
    ENDED,
    LIVE,
    PASSWORD,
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
from user.models.login_token import LoginToken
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
    """The answers of *calls*, started together, in the order of *calls*."""
    failures: list[BaseException] = []
    answers: dict[int, int] = {}

    def answer(at: int, call: Callable[[], int]) -> None:
        answers[at] = call()

    workers = [
        in_thread(partial(answer, at, call), failures)
        for at, call in enumerate(calls)
    ]
    for worker in workers:
        worker.finish(WAIT)
    assert failures == []
    return [answers[at] for at in range(len(calls))]


@contextmanager
def _meeting(target, *names: str):
    """Have the first two calls of *names* of ``target``, taken together, wait
    for each other."""
    barrier = threading.Barrier(2)
    arrived: list[None] = []

    def meeting(real):
        def meet(*args, **kwargs):
            arrived.append(None)
            if len(arrived) <= 2:
                barrier.wait(WAIT)
            return real(*args, **kwargs)

        return meet

    with patch.multiple(
        target, **{name: meeting(getattr(target, name)) for name in names}
    ):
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

    assert answers == [status.HTTP_200_OK] * 2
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
    """As an answer does that gives a session a token and then saves the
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

    with _meeting(logins, "_lock_accounts", "hold_account_of"):
        answers = _at_once(
            lambda: _end(own, leaving).status_code,
            lambda: (
                _call(
                    "delete", "/auth/session", session=leaving.session
                ).status_code
            ),
        )

    assert answers == [status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED]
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

    with _meeting(logins, "lock_account"):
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

    changed_first = [status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED]
    signed_out_first = [status.HTTP_410_GONE, status.HTTP_401_UNAUTHORIZED]
    if who == "another session":
        assert answers == changed_first
    else:
        assert answers in (changed_first, signed_out_first)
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

    # The change holds the account by then, so it is always the first.
    assert answers == [status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED]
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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("other", ["a sign-in", "an ending"])
def test_a_sign_in_over_a_session_from_before_a_new_password(other):
    """Django ends that session as it reads it, and the password is checked
    before anything else takes the account."""
    account = _account()
    old = _sign_in(account)
    listed = UserSession.objects.get(session_key=old.session)
    account.set_password(PASSWORD)
    account.save()
    failures: list[BaseException] = []
    answers: list[Any] = []

    def sign_in_again() -> None:
        answers.append(
            _call(
                "post",
                "/auth/login",
                {"email": account.email, "password": PASSWORD},
                old.session,
            )
        )

    with transaction.atomic():
        UserAccount.objects.select_for_update(no_key=True).get(pk=account.pk)
        signing_in = in_thread(sign_in_again, failures)
        assert signing_in.blocked_within(WAIT), failures
        if other == "a sign-in":
            # allauth's receiver of one, after ``last_login``.
            UserSession.objects.purge_and_list(account)
        else:
            get_adapter().end_sessions([listed])
    signing_in.finish(WAIT)

    assert failures == []
    assert [answer.status_code for answer in answers] == [status.HTTP_200_OK]
    meta = answers[0].json()["meta"]
    new = Login(meta["session_token"], meta["access_token"])
    assert _works(account, new) == LIVE
    assert not Session.objects.filter(session_key=old.session).exists()


@pytest.mark.django_db(transaction=True)
def test_a_sign_in_over_somebody_elses_session_takes_the_accounts_in_order():
    """Two of them, each over the other's session, would never end."""
    first, second = sorted((_account(), _account()), key=lambda a: a.pk)
    theirs = _sign_in(second)
    failures: list[BaseException] = []

    def over_it() -> None:
        request = RequestFactory().post("/")
        request.session, request.user = SessionStore(theirs.session), second
        with transaction.atomic():
            get_account_adapter().login(request, first)

    with transaction.atomic():
        UserAccount.objects.select_for_update(no_key=True).get(pk=first.pk)
        signing_in = in_thread(over_it, failures)
        assert signing_in.blocked_within(WAIT), failures
        held = UserAccount.objects.select_for_update(nowait=True)
        assert held.get(pk=second.pk) == second
    signing_in.finish(WAIT)

    assert failures == []
    assert _works(second, theirs) == ENDED


@pytest.fixture
def another_secret_key(settings) -> None:
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"


def _while_its_request_waits(login: Login, read, then: Callable[[], None]):
    """What *read* answers, a request of *login* that has read its session and
    waits for the account, once *then* was done to the session."""
    failures: list[BaseException] = []
    answers: list[Any] = []
    account_id = UserSession.objects.get(session_key=login.session).user_id

    with transaction.atomic():
        UserAccount.objects.select_for_update(no_key=True).get(pk=account_id)
        reading = in_thread(lambda: answers.append(read(login)), failures)
        assert reading.blocked_within(WAIT), failures
        then()
    reading.finish(WAIT)

    assert failures == []
    [answer] = answers
    return answer


def _by_the_app(login: Login) -> Any:
    return _call("get", "/auth/session", session=login.session)


def _by_the_browser(login: Login) -> Any:
    browser = Client()
    browser.cookies[settings.SESSION_COOKIE_NAME] = login.session
    return browser.get(reverse("usersessions_list"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("read", "answers"),
    [
        (_by_the_app, status.HTTP_410_GONE),
        (_by_the_browser, status.HTTP_302_FOUND),
    ],
)
def test_a_session_ended_before_it_gets_a_new_key_gets_none(
    read, answers, request
):
    account = _account()
    own = _sign_in(account)
    listed = UserSession.objects.get(session_key=own.session)
    request.getfixturevalue("another_secret_key")

    answer = _while_its_request_waits(
        own, read, lambda: get_adapter().end_sessions([listed])
    )

    assert answer.status_code == answers
    assert not Session.objects.exists()
    assert not UserSession.objects.exists()
    assert _digests(account) == set()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("read", [_by_the_app, _by_the_browser])
def test_two_requests_at_once_after_a_new_secret_key_share_the_new_key(
    read, request
):
    """The second had read the session under the former key: its customer is
    not signed out, and is not given a second login either."""
    account = _account()
    own = _sign_in(account)
    request.getfixturevalue("another_secret_key")
    first: list[Any] = []

    second = _while_its_request_waits(
        own, read, lambda: first.append(read(own))
    )

    assert [first[0].status_code, second.status_code] == [
        status.HTTP_200_OK
    ] * 2
    [session] = Session.objects.all()
    assert session.session_key != own.session
    assert _works(account, Login(session.session_key, own.api)) == LIVE


def _change_the_key(login: Login) -> None:
    session = SessionStore(login.session)
    assert session.get(SESSION_KEY) is not None
    session.cycle_key()


def _use_a_passkey_again(login: Login) -> None:
    """Django's ``login`` in the login's own session, as a passkey ends."""
    session = SessionStore(login.session)
    account = UserAccount.objects.get(pk=session[SESSION_KEY])
    request = RequestFactory().post("/")
    request.session, request.user = session, account
    with transaction.atomic():
        sign_in(request, account, backend=session[BACKEND_SESSION_KEY])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("step", "left"),
    [
        (_change_the_key, status.HTTP_200_OK),
        (_use_a_passkey_again, status.HTTP_200_OK),
        (_sign_out, status.HTTP_401_UNAUTHORIZED),
    ],
)
def test_whoever_touches_a_login_takes_the_account_first(step, left):
    """An ending holds the account and goes on to all of these. A sign-in
    takes it with ``last_login``, whose receiver has to be the first."""
    account = _account()
    own = _sign_in(account)
    failures: list[BaseException] = []

    with transaction.atomic():
        UserAccount.objects.select_for_update(no_key=True).get(pk=account.pk)
        going_on = in_thread(partial(step, own), failures)
        assert going_on.blocked_within(WAIT), failures
        for rows in (
            AuthToken.objects.filter(digest=own.digest),
            LoginToken.objects.filter(digest=own.digest),
            Session.objects.filter(session_key=own.session),
            UserSession.objects.filter(session_key=own.session),
        ):
            assert len(rows.select_for_update(nowait=True)) == 1
    going_on.finish(WAIT)

    assert failures == []
    assert _token_status(account, own) == left


@pytest.mark.django_db(transaction=True)
def test_a_key_change_takes_the_tokens_link_before_the_session():
    """As an answer that gives a session a token does, and then saves the
    session. It does not take the account."""
    account = _account()
    own = _sign_in(account)
    failures: list[BaseException] = []

    with transaction.atomic():
        list(LoginToken.objects.select_for_update().filter(digest=own.digest))
        changing = in_thread(partial(_change_the_key, own), failures)
        assert changing.blocked_within(WAIT), failures
        session = Session.objects.filter(session_key=own.session)
        assert len(session.select_for_update(nowait=True)) == 1
    changing.finish(WAIT)

    assert failures == []
    assert _token_status(account, own) == status.HTTP_200_OK


def test_a_token_deleted_while_its_session_gets_a_new_key_ends_the_login(
    account,
):
    """Right after the first look at which session it was given to."""
    own, other = _sign_in(account), _sign_in(account)
    looks: list[str] = []

    def then_the_key_changes(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if LoginToken._meta.db_table in sql and not looks:
            looks.append(sql)
            _change_the_key(other)
        return result

    with connection.execute_wrapper(then_the_key_changes):
        logins.end_logins(AuthToken.objects.filter(digest=other.digest))

    assert len(looks) == 1
    assert _digests(account) == {own.digest}
    assert [row.session_key for row in Session.objects.all()] == [own.session]
