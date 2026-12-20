"""What proving an address hands over (``user.services.mailbox_proof``).

Driven through the real headless endpoints. An account with no verified
address goes to whoever proves its address, unless the session that proves
it created the account: every earlier way in ends (password, provider links,
authenticators, other sessions, API and agent tokens), what the proving
session set up stays, and the guest orders follow. An account that already
has a verified address keeps everything, and takes guest orders only through
its own signed-in session.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import timedelta
from types import SimpleNamespace

import pytest
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Client as AgentClient
from allauth.idp.oidc.models import Token as AgentToken
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.core import mail
from django.test import Client
from django.utils import timezone
from knox.models import get_token_model
from rest_framework import status

from order.factories.order import OrderFactory
from order.models.order import Order
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services import mailbox_proof

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"
NEW_PASSWORD = "An0ther-pass-phrase!"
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


def _only_mail_to(email: str):
    [message] = mail.outbox
    assert message.to == [email]
    mail.outbox.clear()
    return message


def _sign_in_by_code(email: str):
    mail.outbox.clear()
    pending = _call("post", "/auth/code/request", {"email": email})
    token = pending.json()["meta"]["session_token"]
    return _call(
        "post",
        "/auth/code/confirm",
        {"code": _code_in(_only_mail_to(email))},
        token=token,
    )


def _code_mail_to(email: str):
    """The one message carrying a code; a provider link also sends its
    connected notice."""
    [message] = [m for m in mail.outbox if m.to == [email] and _has_code(m)]
    mail.outbox.clear()
    return message


def _has_code(message) -> bool:
    return any(p.isdigit() and len(p) == 6 for p in message.body.split())


def _verify_pending_email(response, email: str):
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert _pending_flows(response) == ["verify_email"]
    return _call(
        "post",
        "/auth/email/verify",
        {"key": _code_in(_code_mail_to(email))},
        token=response.json()["meta"]["session_token"],
    )


def _pending_flows(response) -> list[str]:
    return sorted(
        flow["id"]
        for flow in response.json()["data"]["flows"]
        if flow.get("is_pending")
    )


def _password_sign_in(email: str, password: str = PASSWORD):
    return _call("post", "/auth/login", {"email": email, "password": password})


def _signed_in(token: str) -> bool:
    return _call("get", "/auth/session", token=token).status_code == (
        status.HTTP_200_OK
    )


def _google(monkeypatch, settings, sub: str, email: str):
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }

    def verified_by_google(provider, request, token):
        return provider.sociallogin_from_response(
            request, {"sub": sub, "email": email, "email_verified": True}
        )

    monkeypatch.setattr(GoogleProvider, "verify_token", verified_by_google)
    return _call(
        "post",
        "/auth/provider/token",
        {
            "provider": "google",
            "process": "login",
            "token": {"client_id": "test-client", "id_token": "signed"},
        },
    )


def _agent_token(account: UserAccount) -> AgentToken:
    client = AgentClient.objects.create(name="Agent")
    client.set_scopes(["profile", "orders:read"])
    client.save()
    token = AgentToken(
        type=AgentToken.Type.ACCESS_TOKEN,
        client=client,
        user=account,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(secrets.token_urlsafe(32))
    token.set_scopes(["orders:read"])
    token.set_user_auth_hash()
    token.save()
    return token


def _unproven_account() -> tuple[UserAccount, list[int]]:
    """Signed up with the mailbox's address by someone else, never
    verified, with every other way in that can exist on such an account."""
    account: UserAccount = UserAccountFactory(
        email=MAILBOX, plain_password=PASSWORD
    )
    EmailAddress.objects.filter(user=account).delete()
    EmailAddress.objects.create(
        user=account, email=MAILBOX, verified=False, primary=True
    )
    SocialAccount.objects.create(
        user=account, provider="google", uid="earlier-link"
    )
    Authenticator.objects.create(
        user=account,
        type=Authenticator.Type.TOTP,
        data={"secret": totp_auth.generate_totp_secret()},
    )
    api_token = get_token_model().objects.create(user=account)[0]
    _agent_token(account)
    return account, [api_token.pk]


def _assert_earlier_ways_in_ended(
    account: UserAccount, earlier_tokens: list[int], *, links: list[str]
):
    assert (
        list(
            SocialAccount.objects.filter(user=account).values_list(
                "uid", flat=True
            )
        )
        == links
    )
    assert list(Authenticator.objects.filter(user=account)) == []
    assert list(get_token_model().objects.filter(pk__in=earlier_tokens)) == []
    assert list(AgentToken.objects.filter(user=account)) == []


def _owner_of(order: Order) -> int | None:
    return Order.objects.all_with_deleted().get(pk=order.pk).user_id


class TestAnAccountWithNoVerifiedAddress:
    def test_a_sign_in_code_hands_it_to_the_mailbox(self):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_200_OK
        account.refresh_from_db()
        assert not account.has_usable_password()
        _assert_earlier_ways_in_ended(account, earlier_tokens, links=[])
        assert _signed_in(confirmed.json()["meta"]["session_token"])
        assert _owner_of(order) == account.pk

    def test_a_reset_link_proves_the_address_and_keeps_its_password(self):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        mail.outbox.clear()
        requested = _call("post", "/auth/password/request", {"email": MAILBOX})
        assert requested.status_code == status.HTTP_200_OK
        key = re.search(
            r"/password/reset/key/([^\s/]+)", _only_mail_to(MAILBOX).body
        )[1]

        reset = _call(
            "post",
            "/auth/password/reset",
            {"key": key, "password": NEW_PASSWORD},
        )

        assert reset.status_code == status.HTTP_401_UNAUTHORIZED
        assert EmailAddress.objects.get(user=account).verified
        _assert_earlier_ways_in_ended(account, earlier_tokens, links=[])
        assert _owner_of(order) == account.pk
        assert (
            _password_sign_in(MAILBOX, NEW_PASSWORD).status_code
            == status.HTTP_200_OK
        )

    def test_a_provider_sign_in_keeps_only_its_own_link(
        self, monkeypatch, settings
    ):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        mail.outbox.clear()

        verified = _verify_pending_email(
            _google(monkeypatch, settings, "mailbox-owner", MAILBOX), MAILBOX
        )

        assert verified.status_code == status.HTTP_200_OK
        assert verified.json()["data"]["user"]["id"] == account.pk
        _assert_earlier_ways_in_ended(
            account, earlier_tokens, links=["mailbox-owner"]
        )
        assert _owner_of(order) == account.pk

    def test_its_own_signup_session_keeps_everything(self):
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        mail.outbox.clear()
        created = _call(
            "post", "/auth/signup", {"email": MAILBOX, "password": PASSWORD}
        )

        verified = _verify_pending_email(created, MAILBOX)

        assert verified.status_code == status.HTTP_200_OK
        account = UserAccount.objects.get(email=MAILBOX)
        assert account.has_usable_password()
        assert _signed_in(verified.json()["meta"]["session_token"])
        assert _owner_of(order) == account.pk

    def test_staff_marking_it_verified_ends_and_attaches_nothing(self):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        address = EmailAddress.objects.get(user=account)
        address.verified = True
        address.save(update_fields=["verified"])
        staff = UserAccountFactory(email="staff@example.com")

        mailbox_proof.on_address_verified(
            SimpleNamespace(user=staff, session={}), address
        )

        account.refresh_from_db()
        assert account.has_usable_password()
        assert SocialAccount.objects.filter(user=account).count() == 1
        assert AgentToken.objects.filter(user=account).count() == 1
        assert (
            get_token_model().objects.filter(pk__in=earlier_tokens).count() == 1
        )
        assert _owner_of(order) is None


class TestAnAccountWithAVerifiedAddress:
    def _account(self) -> UserAccount:
        account: UserAccount = UserAccountFactory(
            email="first@example.com", plain_password=PASSWORD
        )
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email="first@example.com", verified=True, primary=True
        )
        return account

    def test_a_code_to_another_of_its_addresses_keeps_mfa_and_attaches_nothing(
        self,
    ):
        account = self._account()
        Authenticator.objects.create(
            user=account,
            type=Authenticator.Type.TOTP,
            data={"secret": totp_auth.generate_totp_secret()},
        )
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_401_UNAUTHORIZED
        assert _pending_flows(confirmed) == ["mfa_authenticate"]
        account.refresh_from_db()
        assert account.has_usable_password()
        assert Authenticator.objects.filter(user=account).count() == 1
        assert _owner_of(order) is None

    def test_a_code_through_it_changes_nothing(self):
        account = self._account()
        earlier = _password_sign_in("first@example.com").json()["meta"][
            "session_token"
        ]
        SocialAccount.objects.create(user=account, provider="google", uid="1")
        token = get_token_model().objects.create(user=account)[0]

        confirmed = _sign_in_by_code("first@example.com")

        assert confirmed.status_code == status.HTTP_200_OK
        account.refresh_from_db()
        assert account.has_usable_password()
        assert SocialAccount.objects.filter(user=account).count() == 1
        assert get_token_model().objects.filter(pk=token.pk).exists()
        assert _signed_in(earlier)

    def test_its_signed_in_session_adding_the_address_attaches_its_orders(
        self,
    ):
        account = self._account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        session = _password_sign_in("first@example.com").json()["meta"][
            "session_token"
        ]
        mail.outbox.clear()
        added = _call(
            "post", "/account/email", {"email": MAILBOX}, token=session
        )
        assert added.status_code == status.HTTP_200_OK, added.json()

        verified = _call(
            "post",
            "/auth/email/verify",
            {"key": _code_in(_only_mail_to(MAILBOX))},
            token=session,
        )

        assert verified.status_code == status.HTTP_200_OK, verified.json()
        assert _owner_of(order) == account.pk
        account.refresh_from_db()
        assert account.has_usable_password()
