"""A token works only while its login exists.

Over the real endpoints, on the session engine production runs. However a
session ends, the token it was given is refused from then on
(``core.api.tokens``), and no other login of the customer is.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

import pytest
from allauth.account.internal.flows import reauthentication
from allauth.account.models import EmailAddress
from allauth.socialaccount.providers.google.provider import GoogleProvider
from allauth.usersessions.adapter import get_adapter
from allauth.usersessions.internal.flows.sessions import end_other_sessions
from allauth.usersessions.models import UserSession
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY, login
from django.contrib.sessions.models import Session
from django.core import mail, management
from django.core.cache import cache
from django.db import OperationalError, connection, transaction
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from knox.auth import TokenAuthentication
from knox.crypto import hash_token
from knox.models import get_token_model
from rest_framework import status

from cart.agent_token import (
    CartTokenInvalid,
    mint_cart_token,
    resolve_cart_token,
)
from cart.factories.cart import CartFactory
from core.api.tokens import (
    BoundedTokenAuthentication,
    SessionTokenStrategy,
    is_auth_token_live,
    is_login_live,
)
from core.session_store import SessionStore
from core.tasks import clear_expired_sessions_task
from settings.security import SESSION_ENGINE
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.concurrency import in_thread
from tests.utils.dispatch import assert_published_once
from tests.utils.login import stored_session
from user.adapter import UserSessionsAdapter
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.models.login_token import LoginToken
from user.services import logins

pytestmark = pytest.mark.django_db

AuthToken = get_token_model()
BASE = "/_allauth/app/v1"
PASSWORD = secrets.token_urlsafe(16)
PUSH = "user.tasks.push_force_logout.apply_async"
WAIT = 30


class Login(NamedTuple):
    session: str
    api: str

    @property
    def digest(self) -> str:
        return hash_token(self.api)


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = SESSION_ENGINE
    cache.clear()


def _account() -> UserAccount:
    account: UserAccount = UserAccountFactory(plain_password=PASSWORD)
    EmailAddress.objects.filter(user=account).delete()
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    return account


@pytest.fixture
def account() -> UserAccount:
    return _account()


def _call(method: str, path: str, body=None, session: str | None = None):
    headers = {"HTTP_X_SESSION_TOKEN": session} if session else {}
    return getattr(Client(), method)(
        f"{BASE}{path}",
        data=json.dumps(body) if body is not None else "",
        content_type="application/json",
        **headers,
    )


def _sign_in(account: UserAccount) -> Login:
    response = _call(
        "post", "/auth/login", {"email": account.email, "password": PASSWORD}
    )
    assert response.status_code == status.HTTP_200_OK
    meta = response.json()["meta"]
    return Login(meta["session_token"], meta["access_token"])


def _mailed_code() -> str:
    return next(
        part
        for part in mail.outbox[-1].body.split()
        if part.isdigit() and len(part) == 6
    )


def _sign_in_by_code(account: UserAccount) -> Login:
    mail.outbox.clear()
    asked = _call("post", "/auth/code/request", {"email": account.email})
    confirmed = _call(
        "post",
        "/auth/code/confirm",
        {"code": _mailed_code()},
        asked.json()["meta"]["session_token"],
    )
    assert confirmed.status_code == status.HTTP_200_OK
    meta = confirmed.json()["meta"]
    return Login(meta["session_token"], meta["access_token"])


def _digests(account: UserAccount) -> set[str]:
    return set(
        AuthToken.objects.filter(user=account).values_list("digest", flat=True)
    )


def _token_status(account: UserAccount, login: Login) -> int:
    return (
        Client()
        .get(
            reverse("user-account-detail", kwargs={"pk": account.pk}),
            HTTP_AUTHORIZATION=f"Bearer {login.api}",
        )
        .status_code
    )


def _works(account: UserAccount, login: Login) -> tuple[bool, bool]:
    """Whether the login's session and its API token are taken."""
    # The token first: a session that is refused is deleted when it is read.
    token = _token_status(account, login)
    session = _call("get", "/auth/session", session=login.session).status_code
    # 401: the session is there and does not sign its customer in any more.
    assert session in {
        status.HTTP_200_OK,
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_410_GONE,
    }
    assert token in {status.HTTP_200_OK, status.HTTP_401_UNAUTHORIZED}
    return session == status.HTTP_200_OK, token == status.HTTP_200_OK


LIVE = (True, True)
ENDED = (False, False)


def _end(caller: Login, *ended: Login):
    ids = list(
        UserSession.objects.filter(
            session_key__in=[login.session for login in ended]
        ).values_list("pk", flat=True)
    )
    assert len(ids) == len(ended)
    return _call("delete", "/auth/sessions", {"sessions": ids}, caller.session)


def _sign_out(login: Login) -> None:
    response = _call("delete", "/auth/session", session=login.session)
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_a_session_ended_from_another_takes_its_token(account):
    own, other, third = (_sign_in(account) for _ in range(3))

    response = _end(own, other)

    assert response.status_code == status.HTTP_200_OK
    assert _works(account, other) == ENDED
    assert _works(account, own) == LIVE
    assert _works(account, third) == LIVE


def test_a_sign_out_takes_its_token(account):
    own, other = _sign_in(account), _sign_in(account)

    _sign_out(own)

    assert _works(account, own) == ENDED
    assert _works(account, other) == LIVE


def test_ending_every_session_takes_every_token(account):
    own, other = _sign_in(account), _sign_in(account)
    stranger = _account()
    theirs = _sign_in(stranger)

    response = _end(own, own, other)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert _works(account, own) == ENDED
    assert _works(account, other) == ENDED
    assert not AuthToken.objects.filter(user=account).exists()
    assert _works(stranger, theirs) == LIVE


def test_allauths_end_of_the_other_sessions_takes_their_tokens(account):
    """The page ``accounts/sessions/`` and a provider's proof of the address
    end them with this call."""
    own, other = _sign_in(account), _sign_in(account)
    request = SimpleNamespace(session=SessionStore(own.session))

    with patch(
        "allauth.usersessions.models.context",
        SimpleNamespace(request=request),
    ):
        end_other_sessions(request, account)

    assert _works(account, own) == LIVE
    assert _works(account, other) == ENDED


def test_a_cart_token_minted_with_the_login_ends_with_it(account):
    own, other = _sign_in(account), _sign_in(account)
    cart = CartFactory(user=account, num_cart_items=0)
    minted, spared = (
        mint_cart_token(cart, AuthToken.objects.get(digest=login.digest))
        for login in (other, own)
    )
    assert resolve_cart_token(minted) == cart

    _end(own, other)

    with pytest.raises(CartTokenInvalid):
        resolve_cart_token(minted)
    assert resolve_cart_token(spared) == cart


def test_a_first_password_ends_the_logins_from_before_it(
    account, django_capture_on_commit_callbacks
):
    UserAccount.objects.filter(pk=account.pk).update(password="!none")
    own, other = _sign_in_by_code(account), _sign_in_by_code(account)
    assert _works(account, other) == LIVE

    with (
        patch(PUSH) as push,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _call(
            "post",
            "/account/password/change",
            {"new_password": secrets.token_urlsafe(16)},
            own.session,
        )
    # The other's sockets too, though only the caller's session was ended.
    assert account.pk in {call.kwargs["args"][0] for call in push.mock_calls}
    assert not _digests(account)

    account.refresh_from_db()
    assert account.has_usable_password()
    assert _works(account, own) == ENDED
    assert _works(account, other) == ENDED


def test_a_password_saved_by_any_other_way_ends_the_logins_before_it(account):
    """No signal, and the session's row is still there."""
    own = _sign_in(account)

    account.set_password(PASSWORD)
    account.save()

    assert Session.objects.filter(session_key=own.session).exists()
    assert _works(account, own) == ENDED


def test_a_password_hashed_anew_at_a_sign_in_ends_the_logins_before_it(
    account, settings
):
    settings.PASSWORD_HASHERS = [
        "django.contrib.auth.hashers.MD5PasswordHasher",
        "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    ]
    account.set_password(PASSWORD)
    account.save()
    before = _sign_in(account)
    settings.PASSWORD_HASHERS = settings.PASSWORD_HASHERS[::-1]

    after = _sign_in(account)

    assert _works(account, before) == ENDED
    assert _works(account, after) == LIVE


def test_a_deactivated_customers_sign_out_holds_once_active_again(account):
    own = _sign_in(account)
    UserAccount.objects.filter(pk=account.pk).update(is_active=False)
    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED

    _call("delete", "/auth/session", session=own.session)
    UserAccount.objects.filter(pk=account.pk).update(is_active=True)

    assert _works(account, own) == ENDED


def test_a_deactivated_customers_token_is_refused_and_not_ended(account):
    own = _sign_in(account)
    UserAccount.objects.filter(pk=account.pk).update(is_active=False)

    assert is_auth_token_live(account.pk, own.digest) is False

    UserAccount.objects.filter(pk=account.pk).update(is_active=True)
    assert _works(account, own) == LIVE


def test_another_customers_sign_in_in_the_same_session_ends_the_one_before(
    account,
):
    """As a passkey does: Django empties the session and tells nobody."""
    before = _sign_in(account)
    request = RequestFactory().post("/")
    request.session, request.user = SessionStore(before.session), account

    login(request, _account(), backend=settings.AUTHENTICATION_BACKENDS[0])

    assert _works(account, before) == ENDED


def test_an_older_copy_of_the_session_saved_later_changes_nothing(account):
    """What a session was given is not in the session's data."""
    own = _sign_in(account)
    older = SessionStore(own.session)
    assert older.get(SESSION_KEY) == str(account.pk)
    request = SimpleNamespace(user=account, session=SessionStore(own.session))
    renewed = Login(
        own.session, SessionTokenStrategy().create_access_token(request)
    )

    older["later"] = True
    older.save()

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED
    assert _works(account, renewed) == LIVE
    _sign_out(renewed)
    assert _works(account, renewed) == ENDED


def test_an_expired_session_ends_its_token_before_any_clean_up(account):
    own, other = _sign_in(account), _sign_in(account)

    Session.objects.filter(session_key=own.session).update(
        expire_date=timezone.now()
    )

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED
    assert _works(account, other) == LIVE


def test_a_session_that_expires_during_the_clean_up_leaves_no_token(account):
    """After the sessions were cleared and before the tokens are."""
    own, other = _sign_in(account), _sign_in(account)
    clear = management.call_command

    def then_it_expires(*args, **kwargs):
        clear(*args, **kwargs)
        Session.objects.filter(session_key=own.session).update(
            expire_date=timezone.now()
        )

    with patch("core.tasks.management.call_command", then_it_expires):
        clear_expired_sessions_task()

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED
    clear_expired_sessions_task()
    assert _digests(account) == {other.digest}


def test_a_session_whose_data_cannot_be_read_has_no_token(account):
    own, other = _sign_in(account), _sign_in(account)

    Session.objects.filter(session_key=own.session).update(session_data="?")

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED
    assert _token_status(account, other) == status.HTTP_200_OK


def test_the_row_decides_and_not_the_sessions_cache_entry(account):
    own = _sign_in(account)
    Session.objects.filter(session_key=own.session).delete()
    assert SessionStore(own.session).get(SESSION_KEY) == str(account.pk)

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED


def test_a_token_that_no_login_has_is_refused(account):
    """As one made by a pod of the release before."""
    own = _sign_in(account)
    _, raw = AuthToken.objects.create(user=account)

    assert (
        _token_status(account, Login("", raw)) == status.HTTP_401_UNAUTHORIZED
    )
    assert _works(account, own) == LIVE


def test_a_session_of_another_account_or_of_staff_is_no_login(account):
    """An id of the platform's staff can equal a customer's."""
    own = _sign_in(account)
    other = _account()
    other.password = account.password
    for user, backend in (
        (other, None),
        (account, PLATFORM_STAFF_BACKEND_PATH),
    ):
        LoginToken.objects.filter(digest=own.digest).update(
            session_key=stored_session(user, backend).session_key
        )
        assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED


def test_a_replaced_secret_key_ends_no_login(account, settings):
    own = _sign_in(account)
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"
    assert _token_status(account, own) == status.HTTP_200_OK

    # Django gives the session a new key when it is next read.
    read = _call("get", "/auth/session", session=own.session)

    session = read.json()["meta"]["session_token"]
    assert session != own.session
    assert _works(account, Login(session, own.api)) == LIVE


def test_a_staff_members_sign_out_ends_no_customers_login(account):
    login = _sign_in(account)
    client = Client()
    UserAccount.objects.filter(pk=account.pk).update(is_staff=True)
    account.refresh_from_db()
    client.force_login(account, backend=PLATFORM_STAFF_BACKEND_PATH)

    client.post(reverse("admin:logout"))

    assert SESSION_KEY not in client.session
    assert _works(account, login) == LIVE


def test_an_ended_login_leaves_no_token_behind(account):
    """Ended ones would use up the customer's limit and push a live one out."""
    own, other, third = (_sign_in(account) for _ in range(3))

    _end(own, other)
    _sign_out(third)

    assert _digests(account) == {own.digest}


def test_the_login_costs_a_request_one_query(account):
    own = _sign_in(account)
    for _ in range(3):
        _sign_in(account)

    with CaptureQueriesContext(connection) as queries:
        BoundedTokenAuthentication().authenticate_credentials(own.api.encode())

    # The token with its customer, knox's look for expired ones, the login.
    assert [
        re.search(r'FROM "(\w+)"', query["sql"])[1] for query in queries
    ] == ["knox_authtoken", "knox_authtoken", "django_session"]


@pytest.mark.parametrize("way", ["ended", "signed out"])
def test_the_customers_sockets_are_told_to_look(
    account, way, django_capture_on_commit_callbacks
):
    own, other = _sign_in(account), _sign_in(account)

    with (
        patch(PUSH) as push,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _end(own, other) if way == "ended" else _sign_out(other)

    # A time of 0: a socket of the release before stays as it is.
    assert_published_once(push, [account.pk, 0])
    assert is_login_live(own.session) is True
    assert is_login_live(other.session) is False


def test_an_ending_that_fails_half_way_ended_nothing(account):
    own, other = _sign_in(account), _sign_in(account)
    sessions = UserSession.objects.filter(session_key=other.session)

    with (
        patch(
            "allauth.usersessions.models.UserSession.end",
            side_effect=RuntimeError,
        ),
        pytest.raises(RuntimeError),
    ):
        get_adapter().end_sessions(sessions)

    assert _works(account, own) == LIVE
    assert _works(account, other) == LIVE


def test_a_session_of_a_way_in_that_is_no_longer_used_has_no_token(
    account, settings
):
    own = _sign_in(account)
    way_in = SessionStore(own.session)[BACKEND_SESSION_KEY]

    settings.AUTHENTICATION_BACKENDS = [
        backend
        for backend in settings.AUTHENTICATION_BACKENDS
        if backend != way_in
    ]

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED


def test_a_customer_who_comes_every_day_signs_in_again_on_the_thirtieth(
    account, monkeypatch
):
    """The token's cap, as its renewal reaches it. The session's row moves with
    that renewal, once a day at most, and with nothing else."""
    own = _sign_in(account)
    now, started = timezone.now, timezone.now()

    for day in range(29):
        monkeypatch.setattr(timezone, "now", lambda d=day: now() + timedelta(d))
        # Its entry would have run out in Redis, whose clock does not move.
        cache.clear()
        clear_expired_sessions_task()
        assert _works(account, own) == LIVE, f"day {day}"
        with CaptureQueriesContext(connection) as again:
            assert _token_status(account, own) == status.HTTP_200_OK
        assert not [
            query for query in again if query["sql"].startswith("UPDATE")
        ], f"day {day}"

    session = Session.objects.get(session_key=own.session)
    assert timedelta(days=29) < session.expire_date - started
    assert session.expire_date - started < timedelta(days=30, minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: now() + timedelta(days=30))
    cache.clear()
    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize("ended", ["gone", "expired"])
def test_a_renewal_brings_no_ended_session_back(account, ended):
    own = _sign_in(account)
    AuthToken.objects.filter(digest=own.digest).update(
        expiry=timezone.now() + timedelta(hours=1)
    )
    session = Session.objects.filter(session_key=own.session)
    run_out = timezone.now() - timedelta(minutes=1)
    session.delete() if ended == "gone" else session.update(expire_date=run_out)

    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED

    left = [] if ended == "gone" else [run_out]
    assert list(session.values_list("expire_date", flat=True)) == left


# ---------------------------------------------------------------------------
# A request whose session cannot be saved. allauth saves it last.
# ---------------------------------------------------------------------------


def _google_answers(monkeypatch, settings, then: Callable[[], None]):
    """Google vouches for nobody, after *then* has happened."""
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }

    def verified(provider, request, token):
        then()
        return provider.sociallogin_from_response(
            request, {"sub": "google-1", "email": "new@example.com"}
        )

    monkeypatch.setattr(GoogleProvider, "verify_token", verified)


PROVIDER_TOKEN = {
    "provider": "google",
    "process": "login",
    "token": {"client_id": "test-client", "id_token": "signed"},
}


def _keeps_its_session_to_itself(response) -> bool:
    return settings.SESSION_COOKIE_NAME not in response.cookies


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view", ["in a transaction", "waits on a provider"])
def test_a_session_ended_while_its_request_runs_answers_as_the_next_one_does(
    monkeypatch, settings, view
):
    account = _account()
    failures: list[BaseException] = []

    def end() -> None:
        in_thread(lambda: SessionStore().delete(session), failures).finish(WAIT)

    if view == "in a transaction":
        session = _sign_in(account).session
        record = reauthentication.record_authentication

        def then_it_ends(*args, **kwargs):
            record(*args, **kwargs)
            end()

        monkeypatch.setattr(
            reauthentication, "record_authentication", then_it_ends
        )
        path, body = "/auth/reauthenticate", {"password": PASSWORD}
    else:
        pending = _call("post", "/auth/code/request", {"email": account.email})
        session = pending.json()["meta"]["session_token"]
        _google_answers(monkeypatch, settings, end)
        path, body = "/auth/provider/token", PROVIDER_TOKEN

    answer = _call("post", path, body, session)
    following = _call("get", "/auth/session", session=session)

    assert failures == []
    assert answer.status_code == status.HTTP_410_GONE
    assert answer["Content-Type"] == "application/json"
    assert answer.json() == following.json()
    assert answer.json()["meta"] == {"is_authenticated": None}
    assert _keeps_its_session_to_itself(answer)
    assert not Session.objects.filter(session_key=session).exists()


@pytest.mark.parametrize("view", ["in a transaction", "waits on a provider"])
def test_a_fault_while_the_session_is_saved_ends_nothing(
    account, monkeypatch, settings, view
):
    own = _sign_in(account)
    if view == "in a transaction":
        session = own.session
        path, body = "/auth/reauthenticate", {"password": PASSWORD}
    else:
        pending = _call("post", "/auth/code/request", {"email": account.email})
        session = pending.json()["meta"]["session_token"]
        _google_answers(monkeypatch, settings, lambda: None)
        path, body = "/auth/provider/token", PROVIDER_TOKEN
    client = Client(
        raise_request_exception=False, headers={"x-session-token": session}
    )

    def away(*args, **kwargs):
        raise OperationalError("away")

    with monkeypatch.context() as patched:
        patched.setattr(Session, "save", away)
        answer = client.post(
            f"{BASE}{path}", json.dumps(body), content_type="application/json"
        )

    assert answer.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert _keeps_its_session_to_itself(answer)
    assert _works(account, own) == LIVE
    assert Session.objects.filter(session_key=session).exists()


# ---------------------------------------------------------------------------
# Two at once. Each request runs on a connection of its own, and the test
# client raises what would be a 500.
# ---------------------------------------------------------------------------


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
