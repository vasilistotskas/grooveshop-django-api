"""A new customer refuses marketing email at the sign-up (django#1199).

``marketing_opt_out`` is a field of every sign-up form
(``ACCOUNT_SIGNUP_FORM_CLASS``), recorded with the account or not at all, and
an address that already has an account answers as it always did.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.test import Client

from emails import optout
from emails.models import MARKETING_WITHOUT_CONSENT, EmailOptOut
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

NEW = "new.shopper@example.com"
PASSWORD = "S3cure-pass-phrase!"


def sign_up(path: str = "/auth/signup", *, email: str = NEW, **extra):
    return Client(raise_request_exception=False).post(
        f"/_allauth/app/v1{path}",
        data=json.dumps({"email": email, "password": PASSWORD, **extra}),
        content_type="application/json",
    )


def refusals() -> list[tuple[str, str, str]]:
    return list(
        EmailOptOut.objects.values_list("address_hash", "type_key", "source")
    )


REFUSED = [
    (
        optout.address_hash(NEW),
        MARKETING_WITHOUT_CONSENT,
        EmailOptOut.Source.SIGNUP,
    )
]


@pytest.mark.parametrize("path", ["/auth/signup", "/auth/webauthn/signup"])
def test_a_refusal_is_recorded_with_the_account(path):
    response = sign_up(path, marketing_opt_out=True)

    assert response.status_code == 401
    account = UserAccount.objects.get(email=NEW)
    assert account.marketing_opted_out_at is None
    assert refusals() == REFUSED


@pytest.mark.parametrize("extra", [{}, {"marketing_opt_out": False}])
def test_a_sign_up_that_says_nothing_or_false_records_nothing(extra):
    assert sign_up(**extra).status_code == 401

    assert UserAccount.objects.filter(email=NEW).exists()
    assert refusals() == []


def test_a_taken_address_answers_the_same_and_records_nothing():
    # Two: allauth writes to one address once in a while only.
    owners = [UserAccountFactory(num_addresses=0) for _ in range(2)]
    for owner in owners:
        EmailAddress.objects.create(
            user=owner, email=owner.email, verified=True, primary=True
        )

    new = sign_up(marketing_opt_out=True)
    taken = sign_up(email=owners[0].email, marketing_opt_out=True)
    silent = sign_up(email=owners[1].email)

    def answer(response):
        body = response.json()
        body["meta"].pop("session_token")
        return response.status_code, body

    assert answer(taken) == answer(new) == answer(silent)
    assert refusals() == REFUSED


def test_a_sign_up_that_fails_after_it_takes_it_along():
    """The account and the refusal are one transaction."""
    written = []

    def fails(*args, **kwargs):
        written.extend(refusals())
        raise RuntimeError("the sign-up failed")

    with patch(
        "allauth.account.internal.flows.signup.complete_signup",
        side_effect=fails,
    ):
        response = sign_up(marketing_opt_out=True)

    assert written == REFUSED
    assert response.status_code == 500
    assert not UserAccount.objects.filter(email=NEW).exists()
    assert refusals() == []


def test_allauths_own_page_offers_it():
    page = Client().get("/accounts/signup/")

    assert page.status_code == 200
    assert 'name="marketing_opt_out"' in page.content.decode()
