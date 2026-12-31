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
import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any, NamedTuple
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from allauth.mfa.webauthn import forms as passkey_forms
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from knox.models import get_token_model
from knox.settings import knox_settings
from rest_framework import status

from core.api.tokens import SessionTokenStrategy
from core.tasks import clear_expired_sessions_task
from settings.security import SESSION_ENGINE
from tests.utils.authenticators import PASSKEY, add_passkey
from tests.utils.concurrency import in_thread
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


class Outcome(NamedTuple):
    """Who is signed in after a sign-in, and what it answers: the account the
    flow is of (``account``), the one who was (``before``), the one it made
    (``new``) or nobody (``None``)."""

    who: str | None
    status: int


SIGNED_IN = Outcome("account", status.HTTP_200_OK)
SIGNED_UP = Outcome("new", status.HTTP_200_OK)
#: allauth refuses it to whoever is signed in already.
REFUSED = Outcome("before", status.HTTP_409_CONFLICT)
#: The first step is refused, so there is no sign-in to complete.
NOTHING_TO_COMPLETE = Outcome("before", status.HTTP_401_UNAUTHORIZED)

#: By a visitor, by the same customer, by another one.
SIGN_INS: dict[str, tuple[Flow, Outcome, Outcome, Outcome]] = {
    "password": (_password, SIGNED_IN, REFUSED, REFUSED),
    "code": (_code, SIGNED_IN, REFUSED, REFUSED),
    "passkey": (_passkey, SIGNED_IN, SIGNED_IN, SIGNED_IN),
    "provider": (_provider, SIGNED_IN, SIGNED_IN, SIGNED_IN),
    "provider sign-up": (_provider_sign_up, SIGNED_UP, SIGNED_UP, SIGNED_UP),
    "sign-up": (_sign_up, SIGNED_UP, REFUSED, REFUSED),
    "passkey sign-up": (_passkey_sign_up, SIGNED_UP, REFUSED, REFUSED),
    "two-step": (
        _two_step,
        SIGNED_IN,
        NOTHING_TO_COMPLETE,
        NOTHING_TO_COMPLETE,
    ),
    # It signs nobody in. A signed-in session answers 200 also when it is the
    # one that the reset has just ended.
    "password reset": (
        _reset,
        Outcome(None, status.HTTP_401_UNAUTHORIZED),
        Outcome(None, status.HTTP_200_OK),
        Outcome("before", status.HTTP_200_OK),
    ),
    "first proof by a reset": (
        _reset_that_proves_the_address,
        Outcome(None, status.HTTP_401_UNAUTHORIZED),
        Outcome(None, status.HTTP_200_OK),
        Outcome("before", status.HTTP_200_OK),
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

    expected = outcomes[["a visitor", "the same", "another"].index(by)]
    assert answer.status_code == expected.status, answer.json()
    new = UserAccount.objects.filter(email=NEW_ADDRESS).first()
    signed_in = {
        "account": account,
        "before": before,
        "new": new,
        None: None,
    }[expected.who]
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


def _token_rows() -> int:
    return get_token_model().objects.count()


def test_the_oldest_login_gets_another_token_when_the_limit_took_its_own():
    account, oldest = _account(), Visitor()
    oldest.sign_in(account)
    others = [Visitor() for _ in range(knox_settings.TOKEN_LIMIT_PER_USER)]
    for visitor in others:
        visitor.sign_in(account)
    assert not oldest.token_works_for(account.pk)

    assert oldest.signed_in_as() == account.pk

    assert oldest.token_works_for(account.pk)
    # In nobody's place: else each would push out the next.
    assert all(visitor.token_works_for(account.pk) for visitor in others)


def _days_later(monkeypatch, days: float) -> None:
    now = timezone.now
    monkeypatch.setattr(timezone, "now", lambda: now() + timedelta(days=days))
    # Redis' clock does not move with it.
    cache.clear()
    clear_expired_sessions_task()


def test_a_customer_who_stayed_away_goes_on_as_long_as_the_session(monkeypatch):
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)

    _days_later(monkeypatch, 8)

    assert not visitor.token_works_for(account.pk)
    assert visitor.signed_in_as() == account.pk
    assert visitor.token_works_for(account.pk)


def test_a_token_that_ran_out_is_not_there_before_it_is_cleaned_up_either():
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    get_token_model().objects.update(
        expiry=timezone.now() - timedelta(minutes=1)
    )

    assert visitor.signed_in_as() == account.pk

    assert visitor.token_works_for(account.pk)


def test_a_login_ends_at_the_cap_whatever_tokens_it_had(monkeypatch):
    """Counted from the sign-in, not from its latest token."""
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    _days_later(monkeypatch, 8)
    visitor.signed_in_as()
    Session.objects.update(expire_date=timezone.now() + timedelta(days=60))
    get_token_model().objects.update(expiry=timezone.now() + timedelta(days=60))

    _days_later(monkeypatch, 21.9)
    assert visitor.token_works_for(account.pk)
    _days_later(monkeypatch, 0.2)
    assert not visitor.token_works_for(account.pk)
    token = visitor.token
    assert visitor.signed_in_as() == account.pk
    assert visitor.token == token, "none in its place"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("had", ["none", "one that is gone"])
def test_of_two_answers_at_once_one_brings_the_token(had, monkeypatch):
    account, visitor = _account(), Visitor()
    if had == "none":
        visitor.session = stored_session(account).session_key
        # allauth's row of the session, which its first request adds.
        visitor.call("get", "/account/email")
    else:
        visitor.sign_in(account)
        get_token_model().objects.all().delete()
    both = threading.Barrier(2)
    give = SessionTokenStrategy._token_in_place_of

    def together(*args):
        both.wait(30)
        return give(*args)

    monkeypatch.setattr(
        SessionTokenStrategy, "_token_in_place_of", staticmethod(together)
    )
    failures: list[BaseException] = []
    answers: list[Any] = []

    def read() -> None:
        reader = Visitor()
        reader.session = visitor.session
        answers.append(reader.call("get", "/auth/session"))
        brought.append(reader.token)

    brought: list[str | None] = []
    workers = [in_thread(read, failures) for _ in range(2)]
    for worker in workers:
        worker.finish(30)

    assert failures == []
    assert [answer.status_code for answer in answers] == [
        status.HTTP_200_OK
    ] * 2
    [visitor.token] = [token for token in brought if token is not None]
    assert visitor.token_works_for(account.pk)
    assert _token_rows() == 1


@pytest.mark.parametrize("first", ["the list", "the page"])
def test_the_list_of_sessions_as_the_first_request_after_a_new_secret_key(
    settings, first
):
    """Reading the list restores each session, this one too."""
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    former = visitor.session
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = "a-new-secret-key-for-this-test-alone"

    if first == "the list":
        answer = visitor.call("get", "/auth/sessions")
        assert [row["is_current"] for row in answer.json()["data"]] == [True]
    else:
        browser = Client()
        browser.cookies[settings.SESSION_COOKIE_NAME] = former
        answer = browser.get(reverse("usersessions_list"))
        visitor.session = browser.cookies[settings.SESSION_COOKIE_NAME].value

    assert answer.status_code == status.HTTP_200_OK
    assert visitor.session != former
    assert visitor.token_works_for(account.pk)
    assert visitor.signed_in_as() == account.pk


def test_an_account_being_deleted_is_given_no_other_token():
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    visitor.call("post", "/auth/reauthenticate", {"password": PASSWORD})

    with patch("user.tasks.delete_user_account_task.apply_async"):
        deleted = Client().post(
            reverse("user-account-delete-account", kwargs={"pk": account.pk}),
            json.dumps({"confirmation": "DELETE"}),
            content_type="application/json",
            headers={
                "Authorization": f"Bearer {visitor.token}",
                "X-Session-Token": visitor.session,
            },
        )

    assert deleted.status_code == status.HTTP_202_ACCEPTED, deleted.json()
    assert not visitor.token_works_for(account.pk)
    assert visitor.signed_in_as() is None
    assert _token_rows() == 0


@pytest.mark.parametrize("used_since", [True, False])
def test_a_passkey_over_a_session_past_its_age_starts_the_login_anew(
    monkeypatch, used_since
):
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    session = visitor.session
    # Both go on by themselves: what has ended is the login's age.
    Session.objects.update(expire_date=timezone.now() + timedelta(days=90))
    get_token_model().objects.update(expiry=timezone.now() + timedelta(days=90))
    _days_later(monkeypatch, 31)
    assert _token_rows() == 1
    if used_since:
        # Refused, and deleted as it is.
        assert not visitor.token_works_for(account.pk)

    assert _passkey(visitor, account).status_code == status.HTTP_200_OK

    assert visitor.session == session
    assert visitor.token_works_for(account.pk)
    _days_later(monkeypatch, 6)
    assert visitor.token_works_for(account.pk)


def test_a_passkey_over_a_session_starts_its_token_anew_too(monkeypatch):
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    session, token = visitor.session, visitor.token
    _days_later(monkeypatch, 6)
    Session.objects.update(expire_date=timezone.now() + timedelta(days=90))
    get_token_model().objects.update(expiry=timezone.now() + timedelta(days=24))
    _days_later(monkeypatch, 23)

    assert _passkey(visitor, account).status_code == status.HTTP_200_OK

    assert (visitor.session, visitor.token) == (session, token)
    row = get_token_model().objects.get()
    # Thirty days and seven, from this sign-in.
    assert timezone.now() - row.created < timedelta(minutes=1)
    assert row.expiry - row.created == knox_settings.TOKEN_TTL
    _days_later(monkeypatch, 2)
    assert visitor.token_works_for(account.pk)


def test_a_changed_address_does_not_start_the_login_anew(monkeypatch):
    """The code proves the new mailbox, not the person once more."""
    account, visitor = _account(), Visitor()
    visitor.sign_in(account)
    _days_later(monkeypatch, 13)
    Session.objects.update(expire_date=timezone.now() + timedelta(days=60))
    _days_later(monkeypatch, 16)
    visitor.signed_in_as()

    answer = _new_address(visitor, account)

    assert answer.status_code == status.HTTP_200_OK
    assert visitor.token_works_for(account.pk)
    _days_later(monkeypatch, 1.1)
    assert not visitor.token_works_for(account.pk)
    token = visitor.token
    assert visitor.signed_in_as() == account.pk
    assert visitor.token == token
