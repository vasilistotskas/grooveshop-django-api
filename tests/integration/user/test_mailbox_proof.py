"""What proving an address hands over (``user.services.mailbox_proof``).

Driven through the real headless endpoints. An account with no verified
address goes to whoever proves its address, unless the session that proves
it created the account: every earlier way in ends (password, provider links,
authenticators, other sessions, API and agent tokens), what the proving
session set up stays, and the guest orders follow. An account that already
has a verified address keeps everything, takes guest orders only for an
address its own signed-in session added, and is never opened through an
address it only added (no reset link, no provider sign-in).
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import timedelta
from types import SimpleNamespace

import pytest
from allauth.account import app_settings as account_settings
from allauth.account import forms as allauth_forms
from allauth.account.internal.flows.email_verification import verify_email
from allauth.account.models import EmailAddress
from allauth.idp.oidc.models import Client as AgentClient
from allauth.idp.oidc.models import Token as AgentToken
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.socialaccount.models import SocialAccount, SocialLogin
from allauth.socialaccount.providers.google.provider import GoogleProvider
from allauth.socialaccount.providers.oauth2.views import (
    OAuth2CallbackView,
    OAuth2LoginView,
)
from allauth.usersessions.models import UserSession
from django.contrib.sessions.backends.cached_db import SessionStore
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from knox.models import get_token_model
from rest_framework import status

from loyalty.models import ReadingStreak
from order import guest_claim
from order.factories.order import OrderFactory
from order.models.order import Order
from tenant.auth_backends import PLATFORM_IDENTITY_ATTR
from tests.utils.signed_out import signed_out_request
from user.adapter import SocialAccountAdapter
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services import mailbox_proof

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = secrets.token_urlsafe(16)
NEW_PASSWORD = secrets.token_urlsafe(16)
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


def _google_app(settings) -> None:
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }


def _google(monkeypatch, settings, sub: str, email: str, *, verified=True):
    _google_app(settings)

    def verified_by_google(provider, request, token):
        return provider.sociallogin_from_response(
            request, {"sub": sub, "email": email, "email_verified": verified}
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


def _unproven_provider_account(uid: str) -> UserAccount:
    """An account a provider's sign-up made for an address nobody proved."""
    account = UserAccountFactory(email=MAILBOX, num_addresses=0)
    EmailAddress.objects.create(
        user=account, email=MAILBOX, verified=False, primary=True
    )
    SocialAccount.objects.create(user=account, provider="google", uid=uid)
    return account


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
    return Order.objects.get(pk=order.pk).user_id


class TestAnAccountWithNoVerifiedAddress:
    def test_handover_clears_the_reading_record_and_badge_choice(self):
        account, _ = _unproven_account()
        ReadingStreak.objects.create(user=account, show_badge=True)

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_200_OK
        assert not ReadingStreak.objects.filter(user=account).exists()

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
        staff = SimpleNamespace(
            pk=account.pk + 1,
            is_authenticated=True,
            **{PLATFORM_IDENTITY_ATTR: True},
        )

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

    def test_an_address_verified_outside_a_request_proves_nothing(self):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        address = EmailAddress.objects.get(user=account)
        address.verified = True
        address.save(update_fields=["verified"])

        mailbox_proof.on_address_verified(None, address)

        account.refresh_from_db()
        assert account.has_usable_password()
        assert SocialAccount.objects.filter(user=account).count() == 1
        assert AgentToken.objects.filter(user=account).count() == 1
        assert (
            get_token_model().objects.filter(pk__in=earlier_tokens).count() == 1
        )
        assert _owner_of(order) is None

    def test_a_platform_identity_with_its_id_ends_and_attaches_nothing(self):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        address = EmailAddress.objects.get(user=account)
        address.verified = True
        address.save(update_fields=["verified"])
        operator = SimpleNamespace(
            pk=account.pk,
            is_authenticated=True,
            **{PLATFORM_IDENTITY_ATTR: True},
        )

        mailbox_proof.on_address_verified(
            SimpleNamespace(user=operator, session={}), address
        )

        account.refresh_from_db()
        assert account.has_usable_password()
        assert SocialAccount.objects.filter(user=account).count() == 1
        assert (
            get_token_model().objects.filter(pk__in=earlier_tokens).count() == 1
        )
        assert _owner_of(order) is None

    def test_a_failed_claim_leaves_the_address_to_prove_again(
        self, monkeypatch
    ):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)

        def fails(user, email):
            raise RuntimeError("claim failed")

        monkeypatch.setattr(guest_claim, "claim_guest_orders", fails)

        with pytest.raises(RuntimeError, match="claim failed"):
            _sign_in_by_code(MAILBOX)

        assert not EmailAddress.objects.get(user=account).verified
        account.refresh_from_db()
        assert account.has_usable_password()
        assert SocialAccount.objects.filter(user=account).count() == 1
        assert (
            get_token_model().objects.filter(pk__in=earlier_tokens).count() == 1
        )
        assert _owner_of(order) is None

    def test_a_later_proof_after_a_failed_one_hands_it_over(self, monkeypatch):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)

        def fails(user, email):
            raise RuntimeError("claim failed")

        with monkeypatch.context() as patched:
            patched.setattr(guest_claim, "claim_guest_orders", fails)
            with pytest.raises(RuntimeError, match="claim failed"):
                _sign_in_by_code(MAILBOX)
        cache.clear()

        confirmed = _sign_in_by_code(MAILBOX)

        assert confirmed.status_code == status.HTTP_200_OK
        assert EmailAddress.objects.get(user=account).verified
        account.refresh_from_db()
        assert not account.has_usable_password()
        _assert_earlier_ways_in_ended(account, earlier_tokens, links=[])
        assert _owner_of(order) == account.pk

    def test_a_reset_finished_signed_into_another_account_hands_it_over(self):
        account, earlier_tokens = _unproven_account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        other: UserAccount = UserAccountFactory(
            email="other@example.com", plain_password=PASSWORD
        )
        EmailAddress.objects.filter(user=other).delete()
        EmailAddress.objects.create(
            user=other, email="other@example.com", verified=True, primary=True
        )
        signed_in = _password_sign_in("other@example.com")
        assert signed_in.status_code == status.HTTP_200_OK
        mail.outbox.clear()
        _call("post", "/auth/password/request", {"email": MAILBOX})
        key = re.search(
            r"/password/reset/key/([^\s/]+)", _only_mail_to(MAILBOX).body
        )[1]

        _call(
            "post",
            "/auth/password/reset",
            {"key": key, "password": NEW_PASSWORD},
            token=signed_in.json()["meta"]["session_token"],
        )

        assert EmailAddress.objects.get(user=account).verified
        _assert_earlier_ways_in_ended(account, earlier_tokens, links=[])
        assert _owner_of(order) == account.pk
        assert (
            _password_sign_in(MAILBOX, NEW_PASSWORD).status_code
            == status.HTTP_200_OK
        )

    def test_a_reset_of_an_account_with_two_addresses_proves_neither(self):
        account, _ = _unproven_account()
        EmailAddress.objects.create(
            user=account, email="second@example.com", verified=False
        )
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        mail.outbox.clear()
        _call("post", "/auth/password/request", {"email": MAILBOX})
        key = re.search(
            r"/password/reset/key/([^\s/]+)", _only_mail_to(MAILBOX).body
        )[1]

        _call(
            "post",
            "/auth/password/reset",
            {"key": key, "password": NEW_PASSWORD},
        )

        assert list(
            EmailAddress.objects.filter(user=account)
            .order_by("email")
            .values_list("email", "verified")
        ) == [(MAILBOX, False), ("second@example.com", False)]
        assert _owner_of(order) is None

    def test_a_later_proof_keeps_the_provider_link_it_signed_in_with(
        self, monkeypatch, settings
    ):
        account = _unproven_provider_account("mailbox-owner")
        mail.outbox.clear()

        verified = _verify_pending_email(
            _google(
                monkeypatch, settings, "mailbox-owner", MAILBOX, verified=False
            ),
            MAILBOX,
        )

        assert verified.status_code == status.HTTP_200_OK, verified.json()
        assert list(
            SocialAccount.objects.filter(user=account).values_list(
                "uid", flat=True
            )
        ) == ["mailbox-owner"]
        assert EmailAddress.objects.get(user=account).verified

    def test_a_proof_that_keeps_the_password_still_ends_earlier_sessions(
        self,
    ):
        """A reset keeps the password it set, so nothing but the proof
        itself ends the sessions signed in before it."""
        account, _ = _unproven_account()
        earlier = Client()
        earlier.force_login(account)
        earlier_key = earlier.session.session_key
        UserSession.objects.create(
            user=account, session_key=earlier_key, ip="192.0.2.1"
        )
        mail.outbox.clear()
        _call("post", "/auth/password/request", {"email": MAILBOX})
        key = re.search(
            r"/password/reset/key/([^\s/]+)", _only_mail_to(MAILBOX).body
        )[1]

        _call(
            "post",
            "/auth/password/reset",
            {"key": key, "password": NEW_PASSWORD},
        )

        assert EmailAddress.objects.get(user=account).verified
        assert not UserSession.objects.filter(session_key=earlier_key).exists()
        assert not SessionStore().exists(earlier_key)

    def test_a_reset_by_an_address_the_record_does_not_name_proves_neither(
        self,
    ):
        account, _ = _unproven_account()
        UserAccount.objects.filter(pk=account.pk).update(
            email="someone.else@example.com"
        )
        mail.outbox.clear()
        _call("post", "/auth/password/request", {"email": MAILBOX})
        key = re.search(
            r"/password/reset/key/([^\s/]+)", _only_mail_to(MAILBOX).body
        )[1]

        _call(
            "post",
            "/auth/password/reset",
            {"key": key, "password": NEW_PASSWORD},
        )

        assert list(
            EmailAddress.objects.filter(user=account).values_list(
                "verified", flat=True
            )
        ) == [False, False]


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

    def test_no_sign_in_code_goes_to_an_address_it_only_added(self):
        account = self._account()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        mail.outbox.clear()

        pending = _call("post", "/auth/code/request", {"email": MAILBOX})
        message = _only_mail_to(MAILBOX)
        unknown = _call(
            "post", "/auth/code/request", {"email": "nobody@example.com"}
        )
        unknown_message = _only_mail_to("nobody@example.com")

        assert pending.status_code == unknown.status_code
        assert _pending_flows(pending) == _pending_flows(unknown)
        assert not _has_code(message)
        assert message.subject == unknown_message.subject
        assert EmailAddress.objects.get(email=MAILBOX).verified is False
        assert _owner_of(order) is None

    def _code_for_an_unproven_account(self):
        """A code to the only address of an account with none verified,
        which it may open; then the account changes before the code is
        used. Returns the account, the code and the session token."""
        account: UserAccount = UserAccountFactory(
            email=MAILBOX, plain_password=PASSWORD
        )
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=True
        )
        mail.outbox.clear()
        pending = _call("post", "/auth/code/request", {"email": MAILBOX})
        code = _code_in(_only_mail_to(MAILBOX))
        return account, code, pending.json()["meta"]["session_token"]

    def _assert_refused(self, used, token):
        assert used.status_code == status.HTTP_400_BAD_REQUEST
        assert [e["code"] for e in used.json()["errors"]] == ["incorrect_code"]
        session = _call("get", "/auth/session", token=token)
        assert session.status_code == status.HTTP_401_UNAUTHORIZED

    def test_a_code_to_an_address_that_no_longer_opens_it_signs_no_one_in(
        self,
    ):
        account, code, token = self._code_for_an_unproven_account()
        EmailAddress.objects.create(
            user=account, email="first@example.com", verified=True
        )

        used = _call("post", "/auth/code/confirm", {"code": code}, token=token)

        self._assert_refused(used, token)
        assert EmailAddress.objects.get(email=MAILBOX).verified is False
        account.refresh_from_db()
        assert account.has_usable_password()

    def test_a_code_to_an_address_the_account_dropped_signs_no_one_in(self):
        account, code, token = self._code_for_an_unproven_account()
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email="first@example.com", verified=True, primary=True
        )

        used = _call("post", "/auth/code/confirm", {"code": code}, token=token)

        self._assert_refused(used, token)
        assert list(EmailAddress.objects.filter(email=MAILBOX)) == []

    def test_a_code_to_an_address_an_unproven_account_replaced_opens_nothing(
        self,
    ):
        """An account with no verified address goes to whoever proves an
        address of it, and an address it has replaced is no longer one."""
        account, code, token = self._code_for_an_unproven_account()
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email="corrected@example.com", primary=True
        )
        account.email = "corrected@example.com"
        account.save(update_fields=["email"])

        used = _call("post", "/auth/code/confirm", {"code": code}, token=token)

        self._assert_refused(used, token)
        account.refresh_from_db()
        assert account.has_usable_password()
        assert list(EmailAddress.objects.filter(email=MAILBOX)) == []

    def test_allauths_own_code_page_refuses_it_too(self):
        account: UserAccount = UserAccountFactory(
            email=MAILBOX, plain_password=PASSWORD
        )
        EmailAddress.objects.filter(user=account).delete()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=True
        )
        browser = Client()
        mail.outbox.clear()
        browser.post(reverse("account_request_login_code"), {"email": MAILBOX})
        code = _code_in(_only_mail_to(MAILBOX))
        EmailAddress.objects.create(
            user=account, email="first@example.com", verified=True
        )

        used = browser.post(
            reverse("account_confirm_login_code"), {"code": code}
        )

        assert used.status_code == status.HTTP_200_OK
        assert used.context["form"].has_error("code", "incorrect_code")
        assert "_auth_user_id" not in browser.session
        assert EmailAddress.objects.get(email=MAILBOX).verified is False

    def test_allauths_own_sign_in_code_page_uses_the_same_rule(self):
        account = self._account()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        mail.outbox.clear()

        Client().post(reverse("account_request_login_code"), {"email": MAILBOX})

        assert not _has_code(_only_mail_to(MAILBOX))
        assert EmailAddress.objects.get(email=MAILBOX).verified is False

    def test_a_sign_in_code_goes_to_the_account_the_address_may_open(
        self, monkeypatch
    ):
        """Two accounts hold the address unverified: the code signs into
        the one it may open, whichever allauth finds first."""
        holder = self._account()
        EmailAddress.objects.create(
            user=holder, email=MAILBOX, verified=False, primary=False
        )
        unproven: UserAccount = UserAccountFactory(
            email=MAILBOX, plain_password=PASSWORD
        )
        EmailAddress.objects.filter(user=unproven).delete()
        EmailAddress.objects.create(
            user=unproven, email=MAILBOX, verified=False, primary=True
        )
        found = allauth_forms.filter_users_by_email

        def holder_first(*args, **kwargs):
            return sorted(found(*args, **kwargs), key=lambda u: u != holder)

        monkeypatch.setattr(
            allauth_forms, "filter_users_by_email", holder_first
        )

        signed_in = _sign_in_by_code(MAILBOX)

        assert signed_in.status_code == status.HTTP_200_OK
        assert list(
            EmailAddress.objects.filter(
                email=MAILBOX, verified=True
            ).values_list("user_id", flat=True)
        ) == [unproven.pk]

    def test_a_provider_signs_in_through_its_verified_address_of_it(
        self, settings
    ):
        """allauth tries the provider's addresses in turn: one only added
        to the account is skipped, a later verified one opens it."""
        account = self._account()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        _google_app(settings)
        sociallogin = SocialLogin(
            account=SocialAccount(provider="google", uid="1"),
            provider=SocialAccountAdapter().get_provider(
                RequestFactory().get("/"), "google"
            ),
            email_addresses=[
                EmailAddress(email=MAILBOX, verified=True),
                EmailAddress(email="first@example.com", verified=True),
            ],
        )

        found = SocialAccountAdapter().authenticate_by_email(sociallogin)

        assert found == (account, "first@example.com")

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

    def test_an_added_address_whose_claim_failed_can_be_added_again(
        self, monkeypatch
    ):
        account = self._account()
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        session = _password_sign_in("first@example.com").json()["meta"][
            "session_token"
        ]

        def fails(user, email):
            raise RuntimeError("claim failed")

        with monkeypatch.context() as patched:
            patched.setattr(guest_claim, "claim_guest_orders", fails)
            mail.outbox.clear()
            _call("post", "/account/email", {"email": MAILBOX}, token=session)
            with pytest.raises(RuntimeError, match="claim failed"):
                _call(
                    "post",
                    "/auth/email/verify",
                    {"key": _code_in(_only_mail_to(MAILBOX))},
                    token=session,
                )
        assert not EmailAddress.objects.filter(email=MAILBOX).exists()
        cache.clear()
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

    def test_a_later_session_proving_an_address_it_did_not_add_attaches_nothing(
        self,
    ):
        account = self._account()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        session = _password_sign_in("first@example.com").json()["meta"][
            "session_token"
        ]
        mail.outbox.clear()
        resent = _call(
            "put", "/account/email", {"email": MAILBOX}, token=session
        )
        assert resent.status_code == status.HTTP_200_OK, resent.json()

        verified = _call(
            "post",
            "/auth/email/verify",
            {"key": _code_in(_only_mail_to(MAILBOX))},
            token=session,
        )

        assert verified.status_code == status.HTTP_200_OK, verified.json()
        assert EmailAddress.objects.get(email=MAILBOX).verified
        assert _owner_of(order) is None

    def test_no_reset_link_goes_to_an_address_it_only_added(self):
        account = self._account()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        mail.outbox.clear()

        requested = _call("post", "/auth/password/request", {"email": MAILBOX})

        assert requested.status_code == status.HTTP_200_OK
        assert mail.outbox == []
        account.refresh_from_db()
        assert account.check_password(PASSWORD)

    def test_no_reset_by_code_is_offered(self):
        """A reset by code mails through allauth's ``send_mail``, not
        ``send_password_reset_mail``, so it would skip ``opens_account``.
        Turning it on needs that guard first."""
        assert account_settings.PASSWORD_RESET_BY_CODE_ENABLED is False

    def test_a_provider_does_not_sign_in_through_an_address_it_only_added(
        self, monkeypatch, settings
    ):
        account = self._account()
        EmailAddress.objects.create(
            user=account, email=MAILBOX, verified=False, primary=False
        )
        order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
        mail.outbox.clear()

        signed_in = _google(monkeypatch, settings, "mailbox-owner", MAILBOX)

        assert signed_in.status_code == status.HTTP_401_UNAUTHORIZED
        assert _pending_flows(signed_in) == ["verify_email"]
        assert list(UserAccount.objects.values_list("pk", flat=True)) == [
            account.pk
        ]
        assert list(SocialAccount.objects.all()) == []
        assert _owner_of(order) is None


@pytest.mark.django_db(transaction=True)
def test_a_proof_outside_a_transaction_is_refused():
    """allauth saves the address verified before it sends the proof, and
    with no transaction nothing undoes that save: the refusal sets the
    address back, so its next proof repeats the handover."""
    account, earlier_tokens = _unproven_account()
    order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
    address = EmailAddress.objects.get(user=account)

    with pytest.raises(ImproperlyConfigured):
        verify_email(signed_out_request(), address)

    assert EmailAddress.objects.get(pk=address.pk).verified is False
    account.refresh_from_db()
    assert account.has_usable_password()
    assert get_token_model().objects.filter(pk__in=earlier_tokens).count() == 1
    assert _owner_of(order) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("page", "view"),
    [
        ("google_login", OAuth2LoginView),
        ("google_callback", OAuth2CallbackView),
    ],
)
def test_a_providers_own_pages_run_outside_a_transaction(
    monkeypatch, settings, page, view
):
    """The storefront sends the visitor to the provider and back through
    allauth's own pages, which wait on the provider."""
    seen: list[bool] = []
    _google_app(settings)

    def answered(self, request, *args, **kwargs):
        seen.append(transaction.get_connection().in_atomic_block)
        return HttpResponse()

    monkeypatch.setattr(view, "dispatch", answered)

    assert Client().get(reverse(page)).status_code == status.HTTP_200_OK
    assert seen == [False]


@pytest.mark.django_db(transaction=True)
def test_a_provider_is_never_waited_on_inside_a_transaction(
    monkeypatch, settings
):
    """The provider's own check of its token runs with no transaction
    open; a signup through it still brings the address's guest orders."""
    order = OrderFactory(user=None, email=MAILBOX, num_order_items=0)
    seen: list[bool] = []
    _google_app(settings)

    def verified_by_google(provider, request, token):
        seen.append(transaction.get_connection().in_atomic_block)
        return provider.sociallogin_from_response(
            request, {"sub": "new", "email": MAILBOX, "email_verified": True}
        )

    monkeypatch.setattr(GoogleProvider, "verify_token", verified_by_google)
    signed_up = _call(
        "post",
        "/auth/provider/token",
        {
            "provider": "google",
            "process": "login",
            "token": {"client_id": "test-client", "id_token": "signed"},
        },
    )

    assert signed_up.status_code == status.HTTP_200_OK
    assert seen == [False]
    assert _owner_of(order) == UserAccount.objects.get(email=MAILBOX).pk
