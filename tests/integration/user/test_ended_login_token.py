"""An ended login ends its API token too, and no other login of the customer.

Over the real endpoints, on the session engine production runs
(``user.services.logins.end_api_access``).
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import timedelta
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.usersessions.internal.flows.sessions import end_other_sessions
from allauth.usersessions.models import UserSession
from django.contrib.auth import BACKEND_SESSION_KEY
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from knox.crypto import hash_token
from knox.models import get_token_model
from rest_framework import status

from cart.agent_token import (
    CartTokenInvalid,
    mint_cart_token,
    resolve_cart_token,
)
from cart.factories.cart import CartFactory
from core.session_store import SessionStore
from core.tasks import clear_expired_sessions_task
from settings.security import SESSION_ENGINE
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.concurrency import in_thread, race
from tests.utils.dispatch import assert_published_once
from user.adapter import UserAccountAdapter
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services import logins

pytestmark = pytest.mark.django_db

AuthToken = get_token_model()
BASE = "/_allauth/app/v1"
PASSWORD = secrets.token_urlsafe(16)
ENDED_PUSH = "user.tasks.push_login_ended.apply_async"
NOTE = "grooveshop_login"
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


def _forget_the_token(login: Login) -> None:
    """As a session signed in before the note was kept."""
    session = SessionStore(login.session)
    del session[NOTE]
    session.save()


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
    session = _call("get", "/auth/session", session=login.session).status_code
    token = _token_status(account, login)
    assert session in {status.HTTP_200_OK, status.HTTP_410_GONE}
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


def test_another_customers_sign_in_takes_the_token_of_the_one_before(account):
    before = _sign_in(account)
    newcomer = _account()
    session = SessionStore(before.session)
    request = Client().get("/").wsgi_request
    request.session, request.user = session, account

    UserAccountAdapter().login(request, newcomer)

    assert _works(account, before) == ENDED
    assert request.user == newcomer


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


def test_a_session_that_names_no_token_takes_those_nobody_names(account):
    own, other, noted = (_sign_in(account) for _ in range(3))
    _forget_the_token(other)
    AuthToken.objects.create(user=account)  # of a session long gone
    stranger = _account()
    theirs = _sign_in(stranger)

    _end(own, other)

    assert _works(account, other) == ENDED
    assert set(
        AuthToken.objects.filter(user=account).values_list("digest", flat=True)
    ) == {own.digest, noted.digest}
    assert _works(stranger, theirs) == LIVE


def test_an_expired_session_names_no_token_as_live(account):
    own, expired = _sign_in(account), _sign_in(account)
    _forget_the_token(own)
    Session.objects.filter(session_key=expired.session).update(
        expire_date=timezone.now() - timedelta(minutes=1)
    )

    _sign_out(own)

    assert not AuthToken.objects.filter(user=account).exists()


def test_a_session_that_is_gone_ends_nothing_more(account):
    """Its own end took its token; it does not count as one that names none."""
    own = _sign_in(account)
    AuthToken.objects.create(user=account)

    logins.end_api_access(account.pk, ["a-session-that-is-gone"])

    assert AuthToken.objects.filter(user=account).count() == 2
    assert _works(account, own) == LIVE


@pytest.mark.parametrize("others", [1, 4])
def test_the_reads_do_not_grow_with_the_sessions(account, others):
    own = _sign_in(account)
    for _ in range(others):
        _sign_in(account)
    _forget_the_token(own)

    with CaptureQueriesContext(connection) as queries:
        logins.end_api_access(account.pk, [own.session])

    # allauth's row, the tokens, the sessions, and Django's delete, which
    # reads its rows.
    statements = [query["sql"].split()[0] for query in queries]
    assert [verb for verb in statements if verb in {"SELECT", "DELETE"}] == [
        "SELECT",
        "SELECT",
        "SELECT",
        "SELECT",
        "DELETE",
    ]


def test_a_staff_members_sign_out_ends_no_customers_token(account):
    """Staff ids are of the public schema: one can equal a customer's."""
    login = _sign_in(account)
    _forget_the_token(login)
    AuthToken.objects.create(user=account)
    client = Client()
    account.is_staff = True
    account.save()
    client.force_login(account, backend=PLATFORM_STAFF_BACKEND_PATH)
    assert client.session[BACKEND_SESSION_KEY] == PLATFORM_STAFF_BACKEND_PATH

    client.post(reverse("admin:logout"))

    assert AuthToken.objects.filter(user=account).count() == 2


@pytest.mark.parametrize("way", ["ended", "signed out"])
def test_only_the_sockets_of_the_ended_login_are_told(
    account, way, django_capture_on_commit_callbacks
):
    own, other = _sign_in(account), _sign_in(account)

    with (
        patch(ENDED_PUSH) as ended,
        patch("user.tasks.push_force_logout.apply_async") as everyone,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _end(own, other) if way == "ended" else _sign_out(other)

    assert_published_once(ended, [account.pk, [other.digest]])
    everyone.assert_not_called()


def test_the_sockets_of_a_login_whose_token_ran_out_are_told_too(
    account, django_capture_on_commit_callbacks
):
    own = _sign_in(account)
    AuthToken.objects.filter(digest=own.digest).delete()

    with (
        patch(ENDED_PUSH) as ended,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _sign_out(own)

    assert_published_once(ended, [account.pk, [own.digest]])


def test_the_nightly_clean_up_takes_the_tokens_of_expired_sessions(account):
    live, expired, unnamed = (_sign_in(account) for _ in range(3))
    _forget_the_token(unnamed)
    Session.objects.filter(
        session_key__in=[expired.session, unnamed.session]
    ).update(expire_date=timezone.now() - timedelta(minutes=1))

    result = clear_expired_sessions_task()

    assert result["tokens_of_expired_sessions"] == 1
    # Which token the unnamed session had is not known: it runs out itself.
    assert set(
        AuthToken.objects.filter(user=account).values_list("digest", flat=True)
    ) == {live.digest, unnamed.digest}
    assert _works(account, live) == LIVE


@pytest.mark.django_db(transaction=True)
def test_two_sessions_ending_at_once_leave_the_third():
    """The second waits for the first, then reads what it left."""
    account = _account()
    first, second, third = (_sign_in(account) for _ in range(3))
    _forget_the_token(first)
    _forget_the_token(second)
    failures: list[BaseException] = []

    with transaction.atomic():
        logins.end_api_access(account.pk, [first.session])
        SessionStore().delete(first.session)
        leaving = in_thread(lambda: _sign_out(second), failures)
        waited = leaving.blocked_within(WAIT)
    leaving.finish(WAIT)

    assert failures == []
    assert waited is True
    assert _works(account, first) == ENDED
    assert _works(account, second) == ENDED
    assert _works(account, third) == LIVE


@pytest.mark.django_db(transaction=True)
def test_a_session_ended_from_another_while_it_signs_out():
    """The other waits for it, and neither request fails."""
    account = _account()
    own, leaving, third = (_sign_in(account) for _ in range(3))
    failures: list[BaseException] = []
    answers: list[int] = []
    waited: list[bool] = []
    workers = []
    end_api_access = logins.end_api_access
    signing_out = threading.get_ident()

    def once_the_other_waits(user_id, session_keys):
        if threading.get_ident() == signing_out:
            worker = in_thread(
                lambda: answers.append(_end(own, leaving).status_code),
                failures,
            )
            workers.append(worker)
            waited.append(worker.blocked_within(WAIT))
        end_api_access(user_id, session_keys)

    with patch.object(logins, "end_api_access", once_the_other_waits):
        _sign_out(leaving)
        for worker in workers:
            worker.finish(WAIT)

    assert failures == []
    assert waited == [True]
    assert answers == [status.HTTP_200_OK]
    assert _works(account, leaving) == ENDED
    assert _works(account, own) == LIVE
    assert _works(account, third) == LIVE


@pytest.mark.django_db(transaction=True)
def test_one_session_ended_twice_at_once_ends_nothing_else():
    account = _account()
    own, other = _sign_in(account), _sign_in(account)
    AuthToken.objects.create(user=account)

    _, failures = race(
        lambda: logins.end_api_access(account.pk, [other.session])
    )

    assert failures == []
    assert _token_status(account, other) == status.HTTP_401_UNAUTHORIZED
    assert _works(account, own) == LIVE
    assert AuthToken.objects.filter(user=account).count() == 2


@pytest.mark.django_db(transaction=True)
def test_a_sign_in_meanwhile_keeps_its_token():
    """It commits between the read of the tokens and that of the sessions."""
    account = _account()
    own = _sign_in(account)
    _forget_the_token(own)
    failures: list[BaseException] = []
    signed_in: list[Login] = []
    reads: list[str] = []

    def sign_in_between(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith("SELECT"):
            reads.append(sql)
            if len(reads) == 2:
                in_thread(
                    lambda: signed_in.append(_sign_in(account)), failures
                ).finish(WAIT)
        return result

    with connection.execute_wrapper(sign_in_between):
        logins.end_api_access(account.pk, [own.session])

    assert failures == []
    assert "knox_authtoken" in reads[1]
    assert "django_session" in reads[2]
    assert _token_status(account, own) == status.HTTP_401_UNAUTHORIZED
    assert _works(account, signed_in[0]) == LIVE
