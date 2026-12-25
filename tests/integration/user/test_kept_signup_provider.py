"""A provider's sign-up waits for a code unless the provider vouches for a free
address (``user.kept_signup``, ``user.adapter``)."""

from __future__ import annotations

import json

import pytest
from allauth.account.models import EmailAddress
from allauth.core.context import request_context
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage import default_storage
from django.core import mail
from django.test import Client
from rest_framework import status

from core.session_store import SessionStore
from tests.integration.user.test_kept_signup import (
    ACCOUNT_MAIL,
    BASE,
    CODE_MAIL,
    RIGHT,
    TYPED,
    _account,
    _at_once,
    _call,
    _code,
    _confirm,
    _correct,
    _held,
    _mails,
    _pending,
    _sign_up,
)
from tests.utils.kept_signups import end_waits, kept
from user import kept_signup
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db


@pytest.fixture
def holders() -> list[UserAccount]:
    """The accounts that hold an address already."""
    return [_held(email) for email in (TYPED["held"], RIGHT["held"])]


@pytest.fixture(params=["free", "held"])
def typed(request, holders) -> str:
    return TYPED[request.param]


def _google_vouches(settings, monkeypatch):
    """Sign in with Google, which says of the visitor what the test says."""
    settings.SOCIALACCOUNT_PROVIDERS = {
        **settings.SOCIALACCOUNT_PROVIDERS,
        "google": {
            **settings.SOCIALACCOUNT_PROVIDERS["google"],
            "APP": {"client_id": "test-client", "secret": "test-secret"},
        },
    }

    def token(**identity):
        def verified(provider, request, token):
            return provider.sociallogin_from_response(
                request, {"sub": "google-user-1", **identity}
            )

        monkeypatch.setattr(GoogleProvider, "verify_token", verified)
        return _call(
            "/auth/provider/token",
            {
                "provider": "google",
                "process": "login",
                "token": {"client_id": "test-client", "id_token": "signed"},
            },
        )

    return token


class TestAProvider:
    @pytest.fixture
    def google(self, settings, monkeypatch):
        return _google_vouches(settings, monkeypatch)

    def _finished(self, response, token=None) -> None:
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert _pending(response) == ["verify_email"]
        assert not SocialAccount.objects.exists()
        token = token or response.json()["meta"]["session_token"]
        _correct(token, RIGHT["free"])
        confirmed = _confirm(token)
        assert confirmed.status_code == status.HTTP_200_OK, confirmed.json()
        account = _account(RIGHT["free"])
        # The code proved this address alone; the provider's own is not the
        # account's, and no notice says that one was replaced.
        assert list(
            EmailAddress.objects.filter(user=account).values_list(
                "email", flat=True
            )
        ) == [RIGHT["free"]]
        assert _mails() == [([RIGHT["free"]], CODE_MAIL)]
        assert list(
            SocialAccount.objects.values_list("user_id", "provider", "uid")
        ) == [(account.pk, "google", "google-user-1")]

    def test_that_gives_an_unproven_address(self, typed, google):
        self._finished(google(email=typed, email_verified=False))

    def test_that_gives_none(self, typed, google):
        started = google()
        assert _pending(started) == ["provider_signup"]
        token = started.json()["meta"]["session_token"]

        self._finished(
            _call("/auth/provider/signup", {"email": typed}, token=token),
            token,
        )

    def test_that_vouches_for_the_address_needs_no_code(self, google):
        response = google(email=TYPED["free"], email_verified=True)

        assert response.status_code == status.HTTP_200_OK
        assert _account(TYPED["free"])
        assert kept() == []

    def test_that_vouches_for_an_address_an_account_only_added(self, google):
        """The address opens no account and is not free: the sign-up is kept,
        and can be corrected."""
        owner = _held("main@example.com")
        EmailAddress.objects.create(
            user=owner, email=TYPED["held"], verified=False, primary=False
        )
        mail.outbox.clear()

        response = google(email=TYPED["held"], email_verified=True)

        assert _mails() == [([TYPED["held"]], ACCOUNT_MAIL)]
        assert len(kept()) == 1
        self._finished(response)

    @pytest.mark.parametrize("proven", [True, False])
    def test_that_vouches_while_a_code_makes_the_account(
        self, google, monkeypatch, proven
    ):
        """The account comes between allauth's look and the save, which waits
        for it: the provider signs in to it, as at any other time. One staff
        made meanwhile has yet to prove the address."""
        hold = kept_signup.hold
        made = []

        def hold_after_the_other(what):
            hold(what)
            if not made:
                made.append(
                    UserAccountFactory(email=TYPED["free"], num_addresses=0)
                )
                EmailAddress.objects.create(
                    user=made[0],
                    email=TYPED["free"],
                    verified=proven,
                    primary=True,
                )

        monkeypatch.setattr(kept_signup, "hold", hold_after_the_other)

        response = google(email=TYPED["free"], email_verified=True)

        if proven:
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["data"]["user"]["id"] == made[0].pk
            assert "signed_up" not in response.json()["meta"]
        else:
            assert response.status_code == status.HTTP_401_UNAUTHORIZED
            assert _pending(response) == ["verify_email"]
        assert kept() == []
        assert list(
            SocialAccount.objects.values_list("user_id", flat=True)
        ) == [made[0].pk]
        assert UserAccount.objects.count() == 1

    def test_that_vouches_while_another_account_adds_the_address(
        self, google, monkeypatch
    ):
        """One it may not open: the sign-up is kept, as a moment later."""
        hold = kept_signup.hold
        owner = _held("main@example.com")

        def hold_after_the_other(what):
            hold(what)
            EmailAddress.objects.get_or_create(user=owner, email=TYPED["free"])

        monkeypatch.setattr(kept_signup, "hold", hold_after_the_other)
        mail.outbox.clear()

        response = google(email=TYPED["free"], email_verified=True)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert _pending(response) == ["verify_email"]
        assert _mails() == [([TYPED["free"]], ACCOUNT_MAIL)]
        assert len(kept()) == 1
        assert not SocialAccount.objects.exists()

    def test_whose_answer_goes_back_to_the_storefront(self, google, rf):
        """allauth's redirect flow for a headless client ends at ``next``."""
        google()
        request = rf.get("/accounts/google/login/callback/")
        request.session = SessionStore()
        request.user = AnonymousUser()
        request._messages = default_storage(request)
        with request_context(request):
            sociallogin = GoogleProvider.verify_token(
                get_adapter().get_provider(request, "google"), request, {}
            )
            sociallogin.state = {"headless": True, "next": "/account"}
            sociallogin.email_addresses = [
                EmailAddress(email=TYPED["free"], verified=False)
            ]
            with pytest.raises(kept_signup.SignupEnded) as ended:
                get_adapter().is_auto_signup_allowed(request, sociallogin)

        assert ended.value.response["Location"] == "/account"
        assert len(kept()) == 1

    def test_begun_twice_begins_again(self, typed, google):
        google(email=typed, email_verified=False)

        assert _pending(google()) == ["provider_signup"]

    def test_whose_account_signed_up_since(self, holders, google):
        token = google(email=TYPED["free"], email_verified=False).json()[
            "meta"
        ]["session_token"]
        code = _code()
        SocialAccount.objects.create(
            user=holders[1], provider="google", uid="google-user-1"
        )

        assert _confirm(token, code).status_code == status.HTTP_409_CONFLICT
        assert kept() == []
        assert not UserAccount.objects.filter(email=TYPED["free"]).exists()


@pytest.mark.django_db(transaction=True)
def test_a_code_and_a_provider_at_once_make_one_account(settings, monkeypatch):
    google = _google_vouches(settings, monkeypatch)
    token = _sign_up(TYPED["free"])
    code = _code()
    end_waits()

    def enter():
        return Client().post(
            f"{BASE}/auth/email/verify",
            data=json.dumps({"key": code}),
            content_type="application/json",
            headers={"X-Session-Token": token},
        )

    answers = _at_once(
        enter,
        lambda: google(email=TYPED["free"], email_verified=True),
    )

    assert max(answer.status_code for answer in answers) < 500
    assert UserAccount.objects.count() == 1
    assert SocialAccount.objects.count() == 1
