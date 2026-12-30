"""Wherever an answer leaves a customer signed in, their session and their API
token both work.

Every way allauth's headless API signs a customer in or confirms who they are,
by a visitor, by the same customer already signed in, and by another one. The
visitor keeps tokens as the storefront's server does: from the answers that say
who is signed in, and one that an answer leaves out stays as it was.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from allauth.mfa.webauthn import forms as passkey_forms
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from rest_framework import status

from settings.security import SESSION_ENGINE
from tests.utils.authenticators import PASSKEY, add_passkey
from tests.utils.login import stored_session
from tests.utils.totp import frozen_totp_clock, totp_code
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.models.login_token import LoginToken

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = secrets.token_urlsafe(16)
NEW_ADDRESS = "someone.new@example.com"
GOOGLE_ID = "google-user-1"


class Visitor:
    session: str | None = None
    token: str | None = None

    def call(self, method: str, path: str, body: Any = None):
        headers = {"X-Session-Token": self.session} if self.session else {}
        response = getattr(Client(), method)(
            f"{BASE}{path}",
            data=json.dumps(body) if body is not None else "",
            content_type="application/json",
            headers=headers,
        )
        meta = response.json().get("meta") or {}
        self.session = meta.get("session_token", self.session)
        self.token = meta.get("access_token", self.token)
        return response

    def sign_in(self, account: UserAccount) -> None:
        self.call(
            "post",
            "/auth/login",
            {"email": account.email, "password": PASSWORD},
        )

    def signed_in_as(self) -> int | None:
        answer = self.call("get", "/auth/session")
        if answer.status_code != status.HTTP_200_OK:
            return None
        return answer.json()["data"]["user"]["id"]

    def token_works_for(self, account_id: int) -> bool:
        return (
            Client()
            .get(
                reverse("user-account-detail", kwargs={"pk": account_id}),
                headers={"Authorization": f"Bearer {self.token}"},
            )
            .status_code
            == status.HTTP_200_OK
        )


def _account(**kwargs) -> UserAccount:
    account: UserAccount = UserAccountFactory(plain_password=PASSWORD, **kwargs)
    EmailAddress.objects.filter(user=account).delete()
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    return account


def _mailed_code() -> str:
    return next(
        part
        for part in mail.outbox[-1].body.split()
        if part.isdigit() and len(part) == 6
    )


@pytest.fixture(autouse=True)
def _as_in_production(settings, monkeypatch):
    settings.SESSION_ENGINE = SESSION_ENGINE
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }
    monkeypatch.setattr(
        GoogleProvider,
        "verify_token",
        lambda provider, request, token: provider.sociallogin_from_response(
            request, json.loads(token["id_token"])
        ),
    )

    # A browser's answer to a passkey challenge cannot be made here: the
    # credential names the row it is of.
    def answered(form):
        credential = form.cleaned_data["credential"]
        return Authenticator.objects.filter(pk=credential["id"]).first()

    for form in (
        passkey_forms.LoginWebAuthnForm,
        passkey_forms.AuthenticateWebAuthnForm,
        passkey_forms.ReauthenticateWebAuthnForm,
    ):
        monkeypatch.setattr(form, "clean_credential", answered, raising=False)
    monkeypatch.setattr(
        passkey_forms.SignupWebAuthnForm,
        "clean",
        lambda form: form.cleaned_data,
    )
    cache.clear()
    mail.outbox.clear()
    with frozen_totp_clock():
        yield


def _password(visitor: Visitor, account: UserAccount):
    return visitor.call(
        "post", "/auth/login", {"email": account.email, "password": PASSWORD}
    )


def _code(visitor: Visitor, account: UserAccount):
    visitor.call("post", "/auth/code/request", {"email": account.email})
    return visitor.call("post", "/auth/code/confirm", {"code": _mailed_code()})


def _passkey(visitor: Visitor, account: UserAccount):
    add_passkey(account)
    row = Authenticator.objects.get(user=account, type=PASSKEY)
    return visitor.call(
        "post", "/auth/webauthn/login", {"credential": {"id": row.pk}}
    )


def _google(visitor: Visitor, **identity):
    return visitor.call(
        "post",
        "/auth/provider/token",
        {
            "provider": "google",
            "process": "login",
            "token": {
                "client_id": "test-client",
                "id_token": json.dumps({"sub": GOOGLE_ID, **identity}),
            },
        },
    )


def _provider(visitor: Visitor, account: UserAccount):
    SocialAccount.objects.create(user=account, provider="google", uid=GOOGLE_ID)
    return _google(visitor, email=account.email, email_verified=True)


def _provider_sign_up(visitor: Visitor, account: UserAccount):
    _google(visitor, email=NEW_ADDRESS, email_verified=False)
    return visitor.call("post", "/auth/email/verify", {"key": _mailed_code()})


def _sign_up(visitor: Visitor, account: UserAccount):
    refused = visitor.call(
        "post", "/auth/signup", {"email": NEW_ADDRESS, "password": PASSWORD}
    )
    if refused.status_code == status.HTTP_409_CONFLICT:
        return refused
    return visitor.call("post", "/auth/email/verify", {"key": _mailed_code()})


def _passkey_sign_up(visitor: Visitor, account: UserAccount):
    refused = visitor.call(
        "post", "/auth/webauthn/signup", {"email": NEW_ADDRESS}
    )
    if refused.status_code == status.HTTP_409_CONFLICT:
        return refused
    visitor.call("post", "/auth/email/verify", {"key": _mailed_code()})
    return visitor.call(
        "put",
        "/auth/webauthn/signup",
        {"name": "Laptop", "credential": {"id": "new"}},
    )


def _two_step(visitor: Visitor, account: UserAccount):
    secret = generate_totp_secret()
    TOTP.activate(account, secret)
    _code(visitor, account)
    return visitor.call(
        "post", "/auth/2fa/authenticate", {"code": totp_code(secret)}
    )


def _reset_that_proves_the_address(visitor: Visitor, account: UserAccount):
    EmailAddress.objects.filter(user=account).update(verified=False)
    return _reset(visitor, account)


def _reset(visitor: Visitor, account: UserAccount):
    visitor.call("post", "/auth/password/request", {"email": account.email})
    key = mail.outbox[-1].body.split("/password/reset/key/")[1].split()[0]
    return visitor.call(
        "post",
        "/auth/password/reset",
        {"key": key.rstrip("/"), "password": secrets.token_urlsafe(16)},
    )


def _new_address(visitor: Visitor, account: UserAccount):
    visitor.call("post", "/account/email", {"email": NEW_ADDRESS})
    return visitor.call("post", "/auth/email/verify", {"key": _mailed_code()})


def _confirm_password(visitor: Visitor, account: UserAccount):
    return visitor.call("post", "/auth/reauthenticate", {"password": PASSWORD})


def _confirm_code(visitor: Visitor, account: UserAccount):
    visitor.call(
        "post", "/auth/reauthenticate/code/request", {"email": account.email}
    )
    return visitor.call(
        "post", "/auth/reauthenticate/code/confirm", {"code": _mailed_code()}
    )


def _confirm_app(visitor: Visitor, account: UserAccount):
    secret = generate_totp_secret()
    TOTP.activate(account, secret)
    return visitor.call(
        "post", "/auth/2fa/reauthenticate", {"code": totp_code(secret)}
    )


def _confirm_passkey(visitor: Visitor, account: UserAccount):
    add_passkey(account)
    row = Authenticator.objects.get(user=account, type=PASSKEY)
    return visitor.call(
        "post", "/auth/webauthn/reauthenticate", {"credential": {"id": row.pk}}
    )


Flow = Callable[[Visitor, UserAccount], Any]

#: Who is signed in after each: the account the flow is of (``account``), the
#: one who was (``before``), the one it made (``new``) or nobody (``None``).
#: By a visitor, by the same customer, by another one. allauth refuses some to
#: whoever is signed in already.
SIGN_INS: dict[str, tuple[Flow, str | None, str | None, str | None]] = {
    "password": (_password, "account", "before", "before"),
    "code": (_code, "account", "before", "before"),
    "passkey": (_passkey, "account", "account", "account"),
    "provider": (_provider, "account", "account", "account"),
    "provider sign-up": (_provider_sign_up, "new", "new", "new"),
    "sign-up": (_sign_up, "new", "before", "before"),
    "passkey sign-up": (_passkey_sign_up, "new", "before", "before"),
    "two-step": (_two_step, "account", "before", "before"),
    "password reset": (_reset, None, None, "before"),
    "first proof by a reset": (
        _reset_that_proves_the_address,
        None,
        None,
        "before",
    ),
}
CONFIRMATIONS: dict[str, Flow] = {
    "new address": _new_address,
    "password": _confirm_password,
    "code": _confirm_code,
    "app": _confirm_app,
    "passkey": _confirm_passkey,
}


@pytest.mark.parametrize("by", ["a visitor", "the same", "another"])
@pytest.mark.parametrize("way", SIGN_INS)
def test_a_sign_in(way, by):
    flow, *outcomes = SIGN_INS[way]
    account, visitor = _account(), Visitor()
    before = {"a visitor": None, "the same": account, "another": _account()}[by]
    if before is not None:
        visitor.sign_in(before)
        assert visitor.token_works_for(before.pk)
    token = visitor.token

    answer = flow(visitor, account)

    assert answer.status_code < status.HTTP_500_INTERNAL_SERVER_ERROR
    expected = outcomes[["a visitor", "the same", "another"].index(by)]
    new = UserAccount.objects.filter(email=NEW_ADDRESS).first()
    signed_in = {
        "account": account,
        "before": before,
        "new": new,
        None: None,
    }[expected]
    if signed_in is None:
        assert visitor.token == token, "a token of nobody"
    else:
        # Before the session is read again, which would bring one too.
        assert visitor.token_works_for(signed_in.pk)
    assert visitor.signed_in_as() == (signed_in and signed_in.pk)
    if signed_in is not None:
        assert visitor.token_works_for(signed_in.pk)


@pytest.mark.parametrize("way", CONFIRMATIONS)
def test_a_confirmation_that_it_is_them(way):
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)

    answer = CONFIRMATIONS[way](visitor, account)

    assert answer.status_code == status.HTTP_200_OK, answer.json()
    assert visitor.token_works_for(account.pk)
    assert visitor.signed_in_as() == account.pk


def test_a_session_signed_in_elsewhere_brings_its_token_when_it_is_read():
    """On allauth's own pages, where a provider sends the browser back to."""
    account, visitor = _account(), Visitor()
    visitor.session = stored_session(account).session_key

    assert visitor.signed_in_as() == account.pk

    assert visitor.token_works_for(account.pk)
    token = visitor.token
    visitor.signed_in_as()
    assert visitor.token == token, "once"


def test_a_session_that_its_own_request_ends_is_given_no_token():
    """The answer to a reset still names the customer it began with."""
    account, visitor = _account(), Visitor()
    visitor.session = stored_session(account).session_key

    answer = _reset(visitor, account)

    assert answer.json()["meta"] == {"is_authenticated": True}
    assert not LoginToken.objects.exists()
    assert visitor.signed_in_as() is None


def test_an_answer_that_does_not_say_who_is_signed_in_gives_no_token():
    """A client reads none from it, and the session would never get another."""
    account, visitor = _account(), Visitor()
    visitor.session = stored_session(account).session_key

    addresses = visitor.call("get", "/account/email")

    assert addresses.status_code == status.HTTP_200_OK
    assert "access_token" not in (addresses.json().get("meta") or {})
    assert not LoginToken.objects.exists()
