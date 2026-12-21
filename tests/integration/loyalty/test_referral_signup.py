"""The code of the link a new shopper opened, kept at their signup.

It arrives in the ``X-Referral-Code`` header of the request that makes the
account, whichever way the account is made, and it never stops a signup.
"""

from __future__ import annotations

import json

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed, user_signed_up
from django.test import Client
from rest_framework import status

from loyalty import referrals
from loyalty.models import Referral, ReferralCode
from tests.utils.provider_signup import provider_signup
from tests.utils.referrals import invited, referrals_on, shopper
from tests.utils.signed_out import signed_out_request
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

SIGNUP = "/_allauth/app/v1/auth/signup"
NEW = "new.shopper@example.com"


@pytest.fixture(autouse=True)
def _on(db):
    referrals_on()


@pytest.fixture
def referrer(db):
    return shopper("referrer@example.com")


def _sign_up(code: str | None = None, *, email: str = NEW):
    headers = {} if code is None else {"X-Referral-Code": code}
    return Client().post(
        SIGNUP,
        data=json.dumps({"email": email, "password": "S3cure-pass-phrase!"}),
        content_type="application/json",
        headers=headers,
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
    assert _referrer_of(NEW) == referrer.pk


def test_a_code_typed_in_small_letters_and_with_spaces_is_the_same(referrer):
    _sign_up(f" {referrals.code_for(referrer).lower()} ")

    assert _referrer_of(NEW) == referrer.pk


@pytest.mark.parametrize("code", [None, "", "NOSUCHCODE", "x" * 5000])
def test_a_signup_without_a_known_code_goes_on(referrer, code):
    referrals.code_for(referrer)

    response = _sign_up(code)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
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
    assert UserAccount.objects.filter(email=NEW).exists()


def test_the_accounts_own_code_is_not_kept(referrer, caplog):
    request = signed_out_request()
    request.META["HTTP_X_REFERRAL_CODE"] = referrals.code_for(referrer)

    user_signed_up.send(sender=UserAccount, request=request, user=referrer)

    assert not Referral.objects.exists()
    # Expected, so nothing to log as a failure.
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_provider_signup_with_a_code_is_kept(referrer):
    friend = provider_signup(NEW)
    request = signed_out_request()
    request.META["HTTP_X_REFERRAL_CODE"] = referrals.code_for(referrer)

    user_signed_up.send(sender=UserAccount, request=request, user=friend)

    assert _referrer_of(NEW) == referrer.pk


def test_nothing_is_kept_while_rewards_are_off(referrer):
    code = referrals.code_for(referrer)
    referrals_on(referrer=0, friend=0)

    _sign_up(code)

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
