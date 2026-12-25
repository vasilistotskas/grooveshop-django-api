"""Resend of the login code and the email verification code.

Both are allauth's own headless endpoints, switched on with
``ACCOUNT_*_SUPPORTS_RESEND`` / ``..._SUPPORTS_CHANGE`` — the storefront
only proxies them. These tests drive the real endpoints so a settings
regression (the flag off, the cooldown dropped) fails here and not as a
silent "no code arrived" in production.

The views are allauth's, mounted from ``user.code_resend``, which gives a code
sent again its full time.
"""

from __future__ import annotations

import json
import re
import time
from inspect import unwrap
from types import SimpleNamespace

import pytest
from allauth.account import app_settings
from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import resolve, reverse
from rest_framework import status

from core.middleware.allauth_ratelimit import AllAuthRateLimitMiddleware
from tenant.serializers import TenantConfigSerializer
from tests.utils.staff import store_tenant
from user.code_resend import NewCodeNewTimeMixin
from user.factories.account import UserAccountFactory

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"


def _post(client, path, body=None, token=None):
    headers = {"HTTP_X_SESSION_TOKEN": token} if token else {}
    return client.post(
        f"{BASE}{path}",
        data=json.dumps(body or {}),
        content_type="application/json",
        **headers,
    )


def _code_from_last_mail() -> str:
    match = re.search(r"\b([A-Z0-9]{6})\b", mail.outbox[-1].body)
    assert match, mail.outbox[-1].body
    return match.group(1)


@pytest.fixture
def client():
    return Client()


@pytest.mark.django_db
class TestLoginCodeResend:
    def _request_code(self, client, user):
        response = _post(client, "/auth/code/request", {"email": user.email})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        return response.json()["meta"]["session_token"]

    def test_resend_sends_a_fresh_code(self, client):
        user = UserAccountFactory()
        token = self._request_code(client, user)
        first = _code_from_last_mail()
        sent = len(mail.outbox)

        response = _post(client, "/auth/code/resend", token=token)

        assert response.status_code == status.HTTP_200_OK
        assert len(mail.outbox) == sent + 1
        assert mail.outbox[-1].to == [user.email]
        assert _code_from_last_mail() != first

    def test_resend_is_capped_per_pending_flow(self, client, settings):
        user = UserAccountFactory()
        token = self._request_code(client, user)
        quota = settings.ACCOUNT_LOGIN_BY_CODE_SUPPORTS_RESEND

        for _ in range(quota):
            response = _post(client, "/auth/code/resend", token=token)
            assert response.status_code == status.HTTP_200_OK

        response = _post(client, "/auth/code/resend", token=token)
        assert response.status_code == status.HTTP_409_CONFLICT

    def test_resend_without_a_pending_code_is_a_conflict(self, client):
        response = _post(client, "/auth/code/resend")
        assert response.status_code == status.HTTP_409_CONFLICT


@pytest.mark.django_db
class TestEmailVerificationResend:
    def _signup(self, client, email="new.shopper@example.com"):
        response = _post(
            client,
            "/auth/signup",
            {"email": email, "password": PASSWORD},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED, (
            response.content
        )
        pending = [
            flow
            for flow in response.json()["data"]["flows"]
            if flow["id"] == "verify_email"
        ]
        assert pending and pending[0]["is_pending"]
        return response.json()["meta"]["session_token"]

    @staticmethod
    def _end_cooldown():
        cache.clear()

    def test_resend_inside_the_cooldown_is_a_429(self, client):
        token = self._signup(client)

        response = _post(client, "/auth/email/verify/resend", token=token)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    def test_resend_after_the_cooldown_sends_a_fresh_code(self, client):
        token = self._signup(client)
        first = _code_from_last_mail()
        sent = len(mail.outbox)
        self._end_cooldown()

        response = _post(client, "/auth/email/verify/resend", token=token)

        assert response.status_code == status.HTTP_200_OK
        assert len(mail.outbox) == sent + 1
        assert _code_from_last_mail() != first

    def test_resend_is_capped_per_pending_flow(self, client, settings):
        token = self._signup(client)
        quota = settings.ACCOUNT_EMAIL_VERIFICATION_SUPPORTS_RESEND

        for _ in range(quota):
            self._end_cooldown()
            response = _post(client, "/auth/email/verify/resend", token=token)
            assert response.status_code == status.HTTP_200_OK

        self._end_cooldown()
        response = _post(client, "/auth/email/verify/resend", token=token)
        assert response.status_code == status.HTTP_409_CONFLICT

    def test_a_mistyped_address_can_be_corrected_mid_verification(self, client):
        token = self._signup(client, email="typo@exmaple.com")
        self._end_cooldown()

        response = _post(
            client,
            "/account/email",
            {"email": "right@example.com"},
            token=token,
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert mail.outbox[-1].to == ["right@example.com"]
        code = _code_from_last_mail()
        verified = _post(
            client, "/auth/email/verify", {"key": code}, token=token
        )
        assert verified.status_code == status.HTTP_200_OK, verified.content

    def test_the_address_can_only_be_changed_a_bounded_number_of_times(
        self, client, settings
    ):
        token = self._signup(client, email="typo@exmaple.com")
        quota = settings.ACCOUNT_EMAIL_VERIFICATION_SUPPORTS_CHANGE

        for n in range(quota):
            self._end_cooldown()
            response = _post(
                client,
                "/account/email",
                {"email": f"try{n}@example.com"},
                token=token,
            )
            assert response.status_code == status.HTTP_200_OK

        response = _post(
            client,
            "/account/email",
            {"email": "one.too.many@example.com"},
            token=token,
        )
        assert response.status_code == status.HTTP_409_CONFLICT


def test_the_verification_cooldown_reaches_allauth(settings):
    """allauth's own default is 1/10s; the storefront timer mirrors ours."""
    cooldown = settings.ACCOUNT_RESEND_COOLDOWN_SECONDS
    assert app_settings.RATE_LIMITS["confirm_email"] == f"1/{cooldown}s/key"


@pytest.mark.django_db
class TestLoginCodeResendIsThrottledPerIp:
    """allauth rate-limits neither the login-code resend nor its mail, so
    ``AllAuthRateLimitMiddleware`` is the only brake on it."""

    def test_the_resend_route_has_a_ceiling(self, settings):
        settings.DEBUG = False
        settings.DISABLE_CACHE = False
        cache.clear()
        middleware = AllAuthRateLimitMiddleware(
            lambda request: HttpResponse(status=status.HTTP_200_OK)
        )
        request = RequestFactory().post(f"{BASE}/auth/code/resend")

        codes = [middleware(request).status_code for _ in range(5)]

        assert codes[:3] == [status.HTTP_200_OK] * 3
        assert codes[3:] == [status.HTTP_429_TOO_MANY_REQUESTS] * 2


@pytest.mark.django_db
class TestCooldownIsPublished:
    """The storefront timer reads the number allauth enforces."""

    def test_tenant_config_carries_the_cooldown(self, settings):
        settings.ACCOUNT_RESEND_COOLDOWN_SECONDS = 45

        data = TenantConfigSerializer(store_tenant("cooldown_store")).data

        assert data["code_resend_cooldown_seconds"] == 45

    def test_the_field_is_optional_for_a_frontend_first_deploy(self):
        field = TenantConfigSerializer().fields["code_resend_cooldown_seconds"]
        assert field.required is False
        assert field.read_only is False


#: Seconds between two steps of a test: a code of 300 seconds is alive after
#: one, and dead after two unless a new code started its time again.
LATE = 290


@pytest.mark.django_db
class TestANewCodeLivesItsFullTime:
    """A code sent again starts its own time. allauth counts it from the
    first one: sent at 4:50, it died ten seconds later."""

    @pytest.fixture
    def clock(self, monkeypatch):
        """allauth's clock, moved by hand."""
        now = SimpleNamespace(at=time.time())
        monkeypatch.setattr(time, "time", lambda: now.at)
        return now

    @staticmethod
    def _later(clock, seconds=LATE):
        clock.at += seconds
        # The cooldown and the per-IP counters live in Redis, on its clock.
        cache.clear()

    def test_a_sign_in_code(self, client, clock):
        user = UserAccountFactory()
        token = _post(
            client, "/auth/code/request", {"email": user.email}
        ).json()["meta"]["session_token"]

        # Three resends: past allauth's 15 minutes for the whole sign-in too.
        for _ in range(3):
            self._later(clock)
            resent = _post(client, "/auth/code/resend", token=token)
            assert resent.status_code == status.HTTP_200_OK
        self._later(clock)

        response = _post(
            client,
            "/auth/code/confirm",
            {"code": _code_from_last_mail()},
            token=token,
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_a_code_ends_after_its_own_time(self, client, clock):
        user = UserAccountFactory()
        token = _post(
            client, "/auth/code/request", {"email": user.email}
        ).json()["meta"]["session_token"]
        self._later(clock)
        _post(client, "/auth/code/resend", token=token)
        self._later(clock, 301)

        response = _post(
            client,
            "/auth/code/confirm",
            {"code": _code_from_last_mail()},
            token=token,
        )
        assert response.status_code == status.HTTP_409_CONFLICT

    def test_a_verification_code(self, client, clock):
        token = _post(
            client,
            "/auth/signup",
            {"email": "late@example.com", "password": PASSWORD},
        ).json()["meta"]["session_token"]

        for _ in range(3):
            self._later(clock)
            resent = _post(client, "/auth/email/verify/resend", token=token)
            assert resent.status_code == status.HTTP_200_OK
        self._later(clock)

        response = _post(
            client,
            "/auth/email/verify",
            {"key": _code_from_last_mail()},
            token=token,
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_the_code_to_a_corrected_address(self, client, clock):
        token = _post(
            client,
            "/auth/signup",
            {"email": "typo@exmaple.com", "password": PASSWORD},
        ).json()["meta"]["session_token"]
        self._later(clock)
        changed = _post(
            client,
            "/account/email",
            {"email": "late@example.com"},
            token=token,
        )
        assert changed.status_code == status.HTTP_200_OK
        self._later(clock)

        response = _post(
            client,
            "/auth/email/verify",
            {"key": _code_from_last_mail()},
            token=token,
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_a_refused_resend_starts_nothing(self, client, clock):
        """Inside the cooldown no code is sent, so the time runs on."""
        token = _post(
            client,
            "/auth/signup",
            {"email": "late@example.com", "password": PASSWORD},
        ).json()["meta"]["session_token"]
        clock.at += 20
        refused = _post(client, "/auth/email/verify/resend", token=token)
        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        self._later(clock, 281)

        response = _post(
            client,
            "/auth/email/verify",
            {"key": _code_from_last_mail()},
            token=token,
        )
        assert response.status_code == status.HTTP_409_CONFLICT

    def test_a_taken_address_answers_as_a_new_one(self, client, clock):
        """Which address has an account must not show in how long its codes
        live (``ACCOUNT_PREVENT_ENUMERATION``)."""
        taken = UserAccountFactory()
        answers = []
        for address in (taken.email, "nobody@example.com"):
            token = _post(
                client, "/auth/code/request", {"email": address}
            ).json()["meta"]["session_token"]
            steps = []
            for _ in range(2):
                self._later(clock)
                steps.append(
                    _post(client, "/auth/code/resend", token=token).status_code
                )
            answers.append(steps)
        for address in (taken.email, "another@example.com"):
            token = _post(
                client,
                "/auth/signup",
                {"email": address, "password": PASSWORD},
            ).json()["meta"]["session_token"]
            steps = []
            for _ in range(2):
                self._later(clock)
                steps.append(
                    _post(
                        client, "/auth/email/verify/resend", token=token
                    ).status_code
                )
            answers.append(steps)

        assert answers == [[status.HTTP_200_OK] * 2] * 4

    def test_a_reauthentication_code(self, client, clock):
        user = UserAccountFactory(password=PASSWORD)
        EmailAddress.objects.update_or_create(
            user=user,
            email=user.email,
            defaults={"verified": True, "primary": True},
        )
        user.set_password(PASSWORD)
        user.save()
        token = _post(
            client,
            "/auth/login",
            {"email": user.email, "password": PASSWORD},
        ).json()["meta"]["session_token"]
        asked = _post(
            client,
            "/auth/reauthenticate/code/request",
            {"email": user.email},
            token=token,
        )
        assert asked.status_code == status.HTTP_200_OK, asked.content
        self._later(clock)
        resent = _post(client, "/auth/reauthenticate/code/resend", token=token)
        assert resent.status_code == status.HTTP_200_OK
        self._later(clock)

        response = _post(
            client,
            "/auth/reauthenticate/code/confirm",
            {"code": _code_from_last_mail()},
            token=token,
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_every_route_that_sends_a_code_again_is_ours(self):
        """A route allauth serves itself would bring the old time back."""
        for path in (
            f"{BASE}/auth/code/resend",
            f"{BASE}/auth/email/verify/resend",
            f"{BASE}/auth/reauthenticate/code/resend",
            f"{BASE}/account/email",
            "/accounts/login/code/confirm/",
            "/accounts/confirm-email/",
            "/accounts/reauthenticate/code/confirm/",
        ):
            view = unwrap(resolve(path).func)
            assert issubclass(view.view_class, NewCodeNewTimeMixin), path

    def test_a_code_resent_on_the_sign_in_page(self, client, clock):
        """The page an AI agent's consent signs a shopper in on."""
        user = UserAccountFactory()
        client.post(
            reverse("account_request_login_code"), {"email": user.email}
        )
        page = reverse("account_confirm_login_code")
        for _ in range(3):
            self._later(clock)
            sent = len(mail.outbox)
            client.post(page, {"action": "resend"})
            assert len(mail.outbox) == sent + 1
        self._later(clock)

        client.post(page, {"code": _code_from_last_mail()})

        assert client.session["_auth_user_id"] == str(user.pk)

    def test_opening_the_page_gives_an_old_code_no_more_time(
        self, client, clock
    ):
        user = UserAccountFactory()
        client.post(
            reverse("account_request_login_code"), {"email": user.email}
        )
        page = reverse("account_confirm_login_code")
        self._later(clock)
        assert client.get(page).status_code == status.HTTP_200_OK
        self._later(clock, 11)

        client.post(page, {"code": _code_from_last_mail()})

        assert "_auth_user_id" not in client.session


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method", ["put", "patch", "delete", "head", "options"]
)
def test_the_phone_route_refuses_a_visitor(client, method):
    """allauth answered 500: its view reads a user it never set."""
    response = getattr(client, method)(f"{BASE}/account/phone")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
