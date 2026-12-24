"""Changing the account's email address keeps the session that changed it.

Driven through the real endpoints: the session goes on with a new API token
from the same answer, and every other login of the customer ends, with its
session, API token, outstanding socket ticket, sockets and agent tokens
(``user.services.logins``).
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import timedelta
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_changed
from allauth.headless.constants import Client as HeadlessClient
from allauth.idp.oidc.models import Client as AgentClient
from allauth.idp.oidc.models import Token as AgentToken
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from knox.crypto import hash_token
from knox.models import get_token_model
from rest_framework import status

from core.middleware.channels import _authenticate_ticket_inner
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tests.utils.dispatch import assert_published_once
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

AuthToken = get_token_model()
BASE = "/_allauth/app/v1"
PASSWORD = secrets.token_urlsafe(16)
NEW_ADDRESS = "new.address@example.com"
PUSH = "user.tasks.push_force_logout.apply_async"


class Login(NamedTuple):
    session: str
    api: str

    @property
    def digest(self) -> str:
        return hash_token(self.api)


def _call(method: str, path: str, body=None, session: str | None = None):
    headers = {"HTTP_X_SESSION_TOKEN": session} if session else {}
    return getattr(Client(), method)(
        f"{BASE}{path}",
        data=json.dumps(body) if body is not None else None,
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


def _session_status(login: Login) -> int:
    return _call("get", "/auth/session", session=login.session).status_code


def _account_status(account: UserAccount, api_token: str) -> int:
    return (
        Client()
        .get(
            reverse("user-account-detail", kwargs={"pk": account.pk}),
            HTTP_AUTHORIZATION=f"Bearer {api_token}",
        )
        .status_code
    )


def _socket_ticket(api_token: str) -> str:
    response = Client().post(
        reverse("websocket-ticket"), HTTP_AUTHORIZATION=f"Bearer {api_token}"
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["ticket"]


def _add_address(login: Login, email: str = NEW_ADDRESS) -> str:
    """Add *email* and return the code mailed to it."""
    mail.outbox.clear()
    added = _call("post", "/account/email", {"email": email}, login.session)
    assert added.status_code == status.HTTP_200_OK
    return _code_mailed_to(email)


def _code_mailed_to(email: str) -> str:
    [message] = [m for m in mail.outbox if m.to == [email]]
    return next(
        part
        for part in message.body.split()
        if part.isdigit() and len(part) == 6
    )


def _confirm(login: Login, code: str):
    return _call("post", "/auth/email/verify", {"key": code}, login.session)


def _change_address(login: Login):
    response = _confirm(login, _add_address(login))
    assert response.status_code == status.HTTP_200_OK
    return response


def _agent_token(account: UserAccount) -> AgentToken:
    client = AgentClient.objects.create(name="Agent")
    token = AgentToken(
        type=AgentToken.Type.ACCESS_TOKEN,
        client=client,
        user=account,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(secrets.token_urlsafe(32))
    token.set_user_auth_hash()
    token.save()
    return token


@pytest.fixture
def account() -> UserAccount:
    account: UserAccount = UserAccountFactory(plain_password=PASSWORD)
    EmailAddress.objects.filter(user=account).delete()
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    return account


def test_the_session_that_confirmed_the_address_goes_on(account):
    own = _sign_in(account)

    confirmed = _change_address(own)

    body = confirmed.json()
    assert body["data"]["user"]["email"] == NEW_ADDRESS
    renewed = body["meta"]["access_token"]
    assert renewed != own.api
    assert _account_status(account, renewed) == status.HTTP_200_OK
    assert _account_status(account, own.api) == status.HTTP_401_UNAUTHORIZED
    assert _session_status(own) == status.HTTP_200_OK
    assert "session_token" not in body["meta"], "the session is the same one"
    assert list(
        AuthToken.objects.filter(user=account).values_list("digest", flat=True)
    ) == [hash_token(renewed)]


def test_every_other_login_ends(account):
    own, other = _sign_in(account), _sign_in(account)
    _agent_token(account)
    other_ticket = _socket_ticket(other.api)

    _change_address(own)

    assert _session_status(other) == status.HTTP_410_GONE
    assert _account_status(account, other.api) == status.HTTP_401_UNAUTHORIZED
    assert not AgentToken.objects.filter(user=account).exists()
    found, login = _authenticate_ticket_inner(other_ticket, AuthToken)
    assert isinstance(found, AnonymousUser)
    assert login is None


def test_another_customer_keeps_every_login(account):
    stranger = UserAccountFactory(plain_password=PASSWORD)
    EmailAddress.objects.filter(user=stranger).delete()
    EmailAddress.objects.create(
        user=stranger, email=stranger.email, verified=True, primary=True
    )
    theirs = _sign_in(stranger)
    _agent_token(stranger)

    _change_address(_sign_in(account))

    assert _session_status(theirs) == status.HTTP_200_OK
    assert _account_status(stranger, theirs.api) == status.HTTP_200_OK
    assert AgentToken.objects.filter(user=stranger).count() == 1


def test_the_forced_logout_spares_the_session_through_later_changes(
    account, django_capture_on_commit_callbacks
):
    own = _sign_in(account)
    _sign_in(account)
    kept = own.digest

    for address in (NEW_ADDRESS, "second.address@example.com"):
        code = _add_address(own, address)
        with (
            patch(PUSH) as push,
            django_capture_on_commit_callbacks(execute=True),
        ):
            confirmed = _confirm(own, code)
        renewed = hash_token(confirmed.json()["meta"]["access_token"])
        assert_published_once(push)
        user_id, _revoked_at, *logins = push.call_args.kwargs["args"]
        assert user_id == account.pk
        assert logins == [kept, renewed]
        kept = renewed


def test_the_token_is_on_the_answer_that_changed_the_address_only(account):
    own = _sign_in(account)

    code = _add_address(own)
    wrong = _confirm(own, "000000" if code != "000000" else "111111")
    assert wrong.status_code == status.HTTP_400_BAD_REQUEST
    assert "access_token" not in wrong.json().get("meta", {})
    assert _account_status(account, own.api) == status.HTTP_200_OK

    assert "access_token" in _confirm(own, code).json()["meta"]
    session = _call("get", "/auth/session", session=own.session)
    assert "access_token" not in session.json()["meta"]


def test_choosing_another_primary_address_keeps_the_session_too(account):
    EmailAddress.objects.create(
        user=account, email=NEW_ADDRESS, verified=True, primary=False
    )
    own, other = _sign_in(account), _sign_in(account)

    changed = _call(
        "patch",
        "/account/email",
        {"email": NEW_ADDRESS, "primary": True},
        own.session,
    )

    assert changed.status_code == status.HTTP_200_OK
    renewed = changed.json()["meta"]["access_token"]
    assert _account_status(account, renewed) == status.HTTP_200_OK
    assert _account_status(account, own.api) == status.HTTP_401_UNAUTHORIZED
    assert _session_status(own) == status.HTTP_200_OK
    assert _session_status(other) == status.HTTP_410_GONE


def test_an_address_of_another_account_changes_nothing(account):
    taken = UserAccountFactory(email="taken@example.com")
    EmailAddress.objects.filter(user=taken).delete()
    EmailAddress.objects.create(
        user=taken, email=taken.email, verified=True, primary=True
    )
    own, other = _sign_in(account), _sign_in(account)

    # Adding it answers as a free address does (``_add_address``); only a
    # code read in that mailbox tells that it is taken.
    refused = _confirm(own, _add_address(own, taken.email))

    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert [error["code"] for error in refused.json()["errors"]] == [
        "email_taken"
    ]
    assert "access_token" not in refused.json().get("meta", {})
    for login in (own, other):
        assert _session_status(login) == status.HTTP_200_OK
        assert _account_status(account, login.api) == status.HTTP_200_OK


@pytest.mark.parametrize(
    "case", ["staff", "another customer", "browser client", "signed out"]
)
def test_a_request_of_no_app_session_of_the_customer_keeps_no_login(
    account, case, django_capture_on_commit_callbacks
):
    login, current = _sign_in(account), _sign_in(account)
    signed_in = {
        "staff": SimpleNamespace(
            pk=account.pk,
            is_authenticated=True,
            **{PLATFORM_IDENTITY_ATTR: True},
        ),
        "another customer": UserAccountFactory(),
        "browser client": account,
        "signed out": AnonymousUser(),
    }[case]
    client = (
        HeadlessClient.BROWSER
        if case == "browser client"
        else HeadlessClient.APP
    )
    request = SimpleNamespace(
        user=signed_in,
        session=SessionStore(session_key=current.session),
        allauth=SimpleNamespace(headless=SimpleNamespace(client=client)),
    )

    with (
        patch(PUSH) as push,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _tell_of_a_change(request, account)

    assert not AuthToken.objects.filter(user=account).exists()
    assert not AuthToken.objects.filter(user_id=signed_in.pk).exists()
    assert _session_status(login) == status.HTTP_410_GONE
    assert push.call_args.kwargs["args"][2:] == []


def _tell_of_a_change(request, account: UserAccount) -> None:
    before = EmailAddress.objects.get(user=account)
    after = EmailAddress.objects.create(
        user=account, email=NEW_ADDRESS, verified=True
    )
    email_changed.send(
        sender=EmailAddress,
        request=request,
        user=account,
        from_email_address=before,
        to_email_address=after,
    )


def test_a_change_with_no_request_keeps_no_login(account):
    login = _sign_in(account)

    _tell_of_a_change(None, account)

    assert not AuthToken.objects.filter(user=account).exists()
    assert _session_status(login) == status.HTTP_410_GONE


def test_a_sign_up_that_confirms_its_address_spares_no_login(
    django_capture_on_commit_callbacks,
):
    """Its token comes from its sign-in, and its push is any other change's:
    two values."""
    mail.outbox.clear()
    created = _call(
        "post", "/auth/signup", {"email": NEW_ADDRESS, "password": PASSWORD}
    )
    assert created.status_code == status.HTTP_401_UNAUTHORIZED

    with (
        patch(PUSH) as push,
        django_capture_on_commit_callbacks(execute=True),
    ):
        confirmed = _call(
            "post",
            "/auth/email/verify",
            {"key": _code_mailed_to(NEW_ADDRESS)},
            created.json()["meta"]["session_token"],
        )

    assert confirmed.status_code == status.HTTP_200_OK
    account = UserAccount.objects.get(email=NEW_ADDRESS)
    assert [len(call.kwargs["args"]) for call in push.call_args_list] == [2]
    assert list(
        AuthToken.objects.filter(user=account).values_list("digest", flat=True)
    ) == [hash_token(confirmed.json()["meta"]["access_token"])]


def test_a_password_reset_that_proves_the_address_gives_no_token(account):
    """The signed-in session the reset is finished in ends with it."""
    own = _sign_in(account)
    EmailAddress.objects.filter(user=account).update(verified=False)
    mail.outbox.clear()
    asked = _call("post", "/auth/password/request", {"email": account.email})
    assert asked.status_code == status.HTTP_200_OK
    [message] = mail.outbox
    link = re.search(r"/password/reset/key/([^\s/]+)", message.body)
    assert link

    reset = _call(
        "post",
        "/auth/password/reset",
        {"key": link[1], "password": secrets.token_urlsafe(16)},
        own.session,
    )

    assert EmailAddress.objects.get(user=account).verified
    assert "access_token" not in reset.json()["meta"]
    assert not AuthToken.objects.filter(user=account).exists()
    assert _session_status(own) == status.HTTP_410_GONE


def test_choosing_the_address_that_is_primary_already_ends_nothing(account):
    own, other = _sign_in(account), _sign_in(account)
    _agent_token(account)

    chosen = _call(
        "patch",
        "/account/email",
        {"email": account.email, "primary": True},
        own.session,
    )

    assert chosen.status_code == status.HTTP_200_OK
    assert "access_token" not in chosen.json().get("meta", {})
    for login in (own, other):
        assert _session_status(login) == status.HTTP_200_OK
        assert _account_status(account, login.api) == status.HTTP_200_OK
    assert AgentToken.objects.filter(user=account).count() == 1


def test_a_session_from_before_the_note_was_kept_gets_a_token_too(account):
    """Its sockets are closed with the others, and come back with the token."""
    own = _sign_in(account)
    session = SessionStore(session_key=own.session)
    del session["grooveshop_login"]
    session.save()

    renewed = _change_address(own).json()["meta"]["access_token"]

    assert _account_status(account, renewed) == status.HTTP_200_OK
    assert _session_status(own) == status.HTTP_200_OK
