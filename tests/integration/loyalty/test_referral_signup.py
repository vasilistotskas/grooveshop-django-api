"""The code of the link a new shopper opened, kept at their signup.

It arrives in the ``X-Referral-Code`` header of the sign-up, whichever way they
sign up, is recorded with the account, and never stops a signup.
"""

from __future__ import annotations

import json

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed, user_signed_up
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.core import mail
from django.test import Client
from rest_framework import status

from loyalty import referrals
from loyalty.models import Referral, ReferralCode
from tests.utils.kept_signups import enter_code
from tests.utils.referrals import invited, referrals_on, shopper
from tests.utils.signed_out import signed_out_request
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

NEW = "new.shopper@example.com"


@pytest.fixture(autouse=True)
def _on(db):
    referrals_on()


@pytest.fixture
def referrer(db):
    return shopper("referrer@example.com")


def _post(
    path: str,
    body: dict,
    *,
    code: str | None = None,
    token: str | None = None,
):
    """A request of a browser of its own, unless *token* continues one."""
    headers = {}
    if code is not None:
        headers["X-Referral-Code"] = code
    if token is not None:
        headers["X-Session-Token"] = token
    return Client().post(
        f"/_allauth/app/v1{path}",
        data=json.dumps(body),
        content_type="application/json",
        headers=headers,
    )


def _sign_up(code: str | None = None, *, email: str = NEW):
    return _post(
        "/auth/signup",
        {"email": email, "password": "S3cure-pass-phrase!"},
        code=code,
    )


def _referrer_of(email: str) -> int | None:
    return (
        Referral.objects.filter(friend__email=email)
        .values_list("referrer_id", flat=True)
        .first()
    )


def test_a_signup_with_a_code_is_kept(referrer):
    response = _sign_up(referrals.code_for(referrer))

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    enter_code(response, NEW)
    assert _referrer_of(NEW) == referrer.pk


def test_a_code_typed_in_small_letters_and_with_spaces_is_the_same(referrer):
    enter_code(_sign_up(f" {referrals.code_for(referrer).lower()} "), NEW)

    assert _referrer_of(NEW) == referrer.pk


@pytest.mark.parametrize("code", [None, "", "NOSUCHCODE", "x" * 5000])
def test_a_signup_without_a_known_code_goes_on(referrer, code):
    referrals.code_for(referrer)

    response = _sign_up(code)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert enter_code(response, NEW).status_code == status.HTTP_200_OK
    assert UserAccount.objects.filter(email=NEW).exists()
    assert not Referral.objects.exists()


def test_a_failure_to_keep_the_code_does_not_stop_the_signup(
    referrer, monkeypatch
):
    code = referrals.code_for(referrer)

    def fails(friend, code):
        ReferralCode.objects.create(user=referrer, code="TWICE")

    monkeypatch.setattr(referrals, "record_signup", fails)

    response = _sign_up(code)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert enter_code(response, NEW).status_code == status.HTTP_200_OK
    assert UserAccount.objects.filter(email=NEW).exists()


def test_the_accounts_own_code_is_not_kept(referrer, caplog):
    request = signed_out_request()
    request.META["HTTP_X_REFERRAL_CODE"] = referrals.code_for(referrer)

    user_signed_up.send(sender=UserAccount, request=request, user=referrer)

    assert not Referral.objects.exists()
    # Expected, so nothing to log as a failure.
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


class TestOtherWaysToSignUp:
    """Through the endpoints the storefront posts to, as it posts to them."""

    @pytest.fixture
    def google(self, settings, monkeypatch):
        """Google vouches for a new visitor; the test says with what."""
        settings.SOCIALACCOUNT_PROVIDERS = {
            **settings.SOCIALACCOUNT_PROVIDERS,
            "google": {
                **settings.SOCIALACCOUNT_PROVIDERS["google"],
                "APP": {"client_id": "test-client", "secret": "test-secret"},
            },
        }

        def token(code: str | None, **identity):
            def verified(provider, request, token):
                return provider.sociallogin_from_response(
                    request, {"sub": "google-user-1", **identity}
                )

            monkeypatch.setattr(GoogleProvider, "verify_token", verified)
            return _post(
                "/auth/provider/token",
                {
                    "provider": "google",
                    "process": "login",
                    "token": {"client_id": "test-client", "id_token": "signed"},
                },
                code=code,
            )

        return token

    def test_a_provider_that_gives_a_verified_address(self, referrer, google):
        response = google(
            referrals.code_for(referrer), email=NEW, email_verified=True
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _referrer_of(NEW) == referrer.pk

    def test_a_provider_that_gives_no_address(self, referrer, google):
        """The visitor types one, and that second request is the
        sign-up."""
        pending = google(None)
        assert pending.status_code == status.HTTP_401_UNAUTHORIZED

        response = _post(
            "/auth/provider/signup",
            {"email": NEW},
            code=referrals.code_for(referrer),
            token=pending.json()["meta"]["session_token"],
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        enter_code(pending, NEW)
        assert _referrer_of(NEW) == referrer.pk

    def test_a_passkey(self, referrer):
        response = _post(
            "/auth/webauthn/signup",
            {"email": NEW},
            code=referrals.code_for(referrer),
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        enter_code(response, NEW)
        assert _referrer_of(NEW) == referrer.pk


@pytest.mark.parametrize("referrers", [0, 50])
def test_nothing_is_kept_while_the_friend_would_earn_nothing(
    referrer, referrers
):
    """The code is kept before the visitor chose any cookies, which a reward
    for the referrer alone would not justify."""
    code = referrals.code_for(referrer)
    referrals_on(referrer=referrers, friend=0)

    enter_code(_sign_up(code), NEW)

    assert not Referral.objects.exists()


def test_a_taken_address_answers_the_same_with_a_code(referrer):
    """allauth hides that the address has an account; the code must not
    tell, and must not touch that account."""
    code = referrals.code_for(referrer)
    shopper("taken@example.com")

    taken = _sign_up(code, email="taken@example.com")
    new = _sign_up(code)

    assert taken.status_code == new.status_code
    assert taken.json()["data"] == new.json()["data"]
    assert _referrer_of("taken@example.com") is None


class TestProvenInAnotherSession:
    """An account that exists with an address nobody proved: a session that
    proves it takes the account over (``user.services.mailbox_proof``), and
    the referral recorded with it ends."""

    @staticmethod
    def _unproven(referrer) -> None:
        friend = shopper(NEW)
        EmailAddress.objects.filter(user=friend).update(verified=False)
        invited(friend, referrer)

    def _prove(self, code: str | None):
        """Sign in with the code the mailbox gets, in a browser of its
        own."""
        mail.outbox.clear()
        pending = _post("/auth/code/request", {"email": NEW})
        [message] = mail.outbox
        [emailed] = [
            part
            for part in message.body.split()
            if part.isdigit() and len(part) == 6
        ]
        response = _post(
            "/auth/code/confirm",
            {"code": emailed},
            code=code,
            token=pending.json()["meta"]["session_token"],
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_the_friends_own_link_counts(self, referrer):
        self._unproven(referrer)

        self._prove(referrals.code_for(referrer))

        assert _referrer_of(NEW) == referrer.pk

    def test_the_code_of_whoever_signed_up_does_not(self, referrer):
        self._unproven(shopper("squatter@example.com"))

        self._prove(referrals.code_for(referrer))

        assert _referrer_of(NEW) == referrer.pk

    def test_without_a_code_nobody_invited_them(self, referrer):
        self._unproven(referrer)

        self._prove(None)

        assert not Referral.objects.exists()

    def test_a_proven_account_takes_no_code_when_it_signs_in(self, referrer):
        shopper(NEW)

        self._prove(referrals.code_for(referrer))

        assert not Referral.objects.exists()


def test_an_owner_who_takes_the_account_over_was_invited_by_nobody(referrer):
    """Someone signs up with another person's address and their own code;
    the owner proves the address later, in a session of their own."""
    friend = shopper(NEW)
    EmailAddress.objects.filter(user=friend).update(verified=False)
    invited(friend, referrer)
    address = EmailAddress.objects.get(user=friend)
    address.verified = True
    address.save()

    email_confirmed.send(
        sender=EmailAddress, request=signed_out_request(), email_address=address
    )

    assert not Referral.objects.exists()
