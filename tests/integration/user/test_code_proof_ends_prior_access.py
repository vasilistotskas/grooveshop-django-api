"""A sign-in code that proves an address the account has not verified
hands the account to that mailbox (``user.services.mailbox_proof``).

Driven through the real headless endpoints: the person who set the account
up keeps no way in (password, other sessions, Knox tokens, provider links,
authenticators), the mailbox owner keeps the session the code opened, and a
code through an address already verified changes nothing.
"""

from __future__ import annotations

import json

import pytest
from allauth.account import app_settings as account_settings
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.socialaccount.models import SocialAccount
from django.core import mail
from django.test import Client
from knox.models import get_token_model
from rest_framework import status

from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"
MAILBOX = "mailbox.owner@example.com"


def _call(method: str, path: str, body=None, token=None):
    headers = {"HTTP_X_SESSION_TOKEN": token} if token else {}
    return getattr(Client(), method)(
        f"{BASE}{path}",
        data=json.dumps(body) if body is not None else None,
        content_type="application/json",
        **headers,
    )


def _code_in(message) -> str:
    return next(
        part
        for part in message.body.split()
        if part.isdigit() and len(part) == 6
    )


def _sign_in_by_code(email: str):
    mail.outbox.clear()
    pending = _call("post", "/auth/code/request", {"email": email})
    token = pending.json()["meta"]["session_token"]
    [message] = mail.outbox
    assert message.to == [email]
    return _call(
        "post", "/auth/code/confirm", {"code": _code_in(message)}, token=token
    )


def _password_sign_in(email: str):
    return _call("post", "/auth/login", {"email": email, "password": PASSWORD})


def _signed_in(token: str) -> bool:
    return _call("get", "/auth/session", token=token).status_code == (
        status.HTTP_200_OK
    )


class TestAnUnverifiedAddress:
    def test_an_account_someone_else_signed_up_with_the_address(self):
        created = _call(
            "post", "/auth/signup", {"email": MAILBOX, "password": PASSWORD}
        )
        assert created.status_code == status.HTTP_401_UNAUTHORIZED
        account = UserAccount.objects.get(email=MAILBOX)
        assert account.has_usable_password()

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_200_OK
        account.refresh_from_db()
        assert not account.has_usable_password()
        assert EmailAddress.objects.get(user=account).verified
        assert _password_sign_in(MAILBOX).status_code == (
            status.HTTP_400_BAD_REQUEST
        )
        assert _signed_in(confirmed.json()["meta"]["session_token"])

    def test_a_pending_change_to_the_address_ends_every_earlier_way_in(self):
        account = UserAccountFactory(
            email="first@example.com", plain_password=PASSWORD
        )
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email="first@example.com", verified=True, primary=True
        )
        signed_in = _password_sign_in("first@example.com")
        assert signed_in.status_code == status.HTTP_200_OK
        earlier_session = signed_in.json()["meta"]["session_token"]
        earlier_tokens = list(
            get_token_model()
            .objects.filter(user=account)
            .values_list("pk", flat=True)
        ) + [get_token_model().objects.create(user=account)[0].pk]
        SocialAccount.objects.create(user=account, provider="google", uid="1")
        Authenticator.objects.create(
            user=account,
            type=Authenticator.Type.TOTP,
            data={"secret": totp_auth.generate_totp_secret()},
        )
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_200_OK
        account.refresh_from_db()
        assert not account.has_usable_password()
        assert list(SocialAccount.objects.filter(user=account)) == []
        assert list(Authenticator.objects.filter(user=account)) == []
        assert (
            not get_token_model().objects.filter(pk__in=earlier_tokens).exists()
        )
        assert not _signed_in(earlier_session)
        assert _signed_in(confirmed.json()["meta"]["session_token"])
        assert list(
            EmailAddress.objects.filter(user=account).values_list(
                "email", "verified"
            )
        ) == [(MAILBOX, True)]


class TestAVerifiedAddress:
    def test_a_code_changes_nothing(self):
        account = UserAccountFactory(email=MAILBOX, plain_password=PASSWORD)
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=True, primary=True
        )
        earlier_session = _password_sign_in(MAILBOX).json()["meta"][
            "session_token"
        ]
        SocialAccount.objects.create(user=account, provider="google", uid="1")
        token = get_token_model().objects.create(user=account)[0]

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_200_OK
        account.refresh_from_db()
        assert account.has_usable_password()
        assert SocialAccount.objects.filter(user=account).count() == 1
        assert get_token_model().objects.filter(pk=token.pk).exists()
        assert _signed_in(earlier_session)


def test_a_password_reset_by_code_stays_off():
    """A reset code verifies its address without the step the receiver
    listens to, so it would hand the account over with every earlier way
    in still open. Extend ``end_prior_access_on_code_proof`` first."""
    assert account_settings.PASSWORD_RESET_BY_CODE_ENABLED is False
