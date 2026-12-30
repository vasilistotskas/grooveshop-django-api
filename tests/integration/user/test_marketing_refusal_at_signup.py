"""A new customer refuses marketing email at the sign-up (django#1199).

``marketing_opt_out`` is a field of every sign-up form
(``ACCOUNT_SIGNUP_FORM_CLASS``). A provider's sign-up may need no form, so any
request that creates an account may say the same in ``X-Marketing-Opt-Out``.
The refusal is recorded with the account or not at all, and an address that
already has an account answers as it always did.
"""

from __future__ import annotations

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from allauth.account.signals import user_signed_up
from allauth.socialaccount.providers.google.provider import GoogleProvider
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from django.test import Client
from django.urls import reverse
from rest_framework import status

from emails import optout
from emails.models import MARKETING_WITHOUT_CONSENT, EmailOptOut
from tests.utils.kept_signups import enter_code
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.signup_form import record_marketing_refusal

pytestmark = pytest.mark.django_db

NEW = "new.shopper@example.com"
PASSWORD = "S3cure-pass-phrase!"


def _post(view: str, body: dict, **headers: str):
    return Client(raise_request_exception=False).post(
        reverse(f"headless:app:{view}"),
        data=json.dumps(body),
        content_type="application/json",
        headers={
            name.replace("_", "-"): each for name, each in headers.items()
        },
    )


def sign_up(
    view: str = "account:signup",
    *,
    email: str = NEW,
    header: str | None = None,
    **extra,
):
    return _post(
        view,
        {"email": email, "password": PASSWORD, **extra},
        **_refusing(header),
    )


def _refusing(header: str | None) -> dict[str, str]:
    return {} if header is None else {"X_Marketing_Opt_Out": header}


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


@pytest.mark.parametrize("view", ["account:signup", "mfa:signup_webauthn"])
def test_a_refusal_is_recorded_with_the_account(view):
    response = sign_up(view, marketing_opt_out=True)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert refusals() == []
    enter_code(response, NEW)
    account = UserAccount.objects.get(email=NEW)
    assert account.marketing_opted_out_at is None
    assert account.recorded_marketing_refusal is True
    assert refusals() == REFUSED


@pytest.mark.parametrize("extra", [{}, {"marketing_opt_out": False}])
def test_a_sign_up_that_says_nothing_or_false_records_nothing(extra):
    enter_code(sign_up(**extra), NEW)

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

    assert refusals() == []
    enter_code(new, NEW)
    assert answer(taken) == answer(new) == answer(silent)
    assert refusals() == REFUSED


def test_a_sign_up_that_fails_after_it_takes_it_along():
    """The account and the refusal are one transaction, and the sign-up is
    still there to finish."""
    written = []

    def fails(*args, **kwargs):
        written.extend(refusals())
        raise RuntimeError("the sign-up failed")

    signed_up = sign_up(marketing_opt_out=True)
    with patch.object(user_signed_up, "send", side_effect=fails):
        response = enter_code(
            signed_up, NEW, client=Client(raise_request_exception=False)
        )

    assert written == REFUSED
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not UserAccount.objects.filter(email=NEW).exists()
    assert refusals() == []

    assert enter_code(signed_up, NEW).status_code == status.HTTP_200_OK
    assert refusals() == REFUSED


def test_allauths_own_page_offers_it():
    page = Client().get(reverse("account_signup"))

    assert page.status_code == status.HTTP_200_OK
    assert 'name="marketing_opt_out"' in page.content.decode()


class TestTheHeader:
    @pytest.mark.parametrize("view", ["account:signup", "mfa:signup_webauthn"])
    def test_it_refuses_on_a_form_that_does_not(self, view):
        enter_code(sign_up(view, header="1"), NEW)

        assert refusals() == REFUSED

    def test_with_the_field_it_is_one_row(self):
        enter_code(sign_up(header="1", marketing_opt_out=True), NEW)

        assert refusals() == REFUSED

    @pytest.mark.parametrize("value", ["", "0", "true", "11"])
    def test_another_value_is_no_refusal(self, value):
        enter_code(sign_up(header=value), NEW)

        assert UserAccount.objects.filter(email=NEW).exists()
        assert refusals() == []

    def test_a_taken_address_records_nothing(self):
        owner = UserAccountFactory(num_addresses=0)
        EmailAddress.objects.create(
            user=owner, email=owner.email, verified=True, primary=True
        )

        assert (
            sign_up(email=owner.email, header="1").status_code
            == status.HTTP_401_UNAUTHORIZED
        )

        assert refusals() == []


class TestThroughAProvider:
    """Through the endpoints the storefront posts to, as it posts to them,
    and through allauth's own redirect to the provider and back."""

    @pytest.fixture(autouse=True)
    def _google(self, settings):
        settings.SOCIALACCOUNT_PROVIDERS = {
            **settings.SOCIALACCOUNT_PROVIDERS,
            "google": {
                **settings.SOCIALACCOUNT_PROVIDERS["google"],
                "APP": {"client_id": "test-client", "secret": "test-secret"},
            },
        }

    @pytest.fixture
    def token(self, monkeypatch):
        """Google vouches for a visitor; the test says with what."""

        def post(header: str | None, **identity):
            def verified(provider, request, token):
                return provider.sociallogin_from_response(
                    request, {"sub": "google-user-1", **identity}
                )

            monkeypatch.setattr(GoogleProvider, "verify_token", verified)
            return _post(
                "socialaccount:provider_token",
                {
                    "provider": "google",
                    "process": "login",
                    "token": {"client_id": "test-client", "id_token": "signed"},
                },
                **_refusing(header),
            )

        return post

    @pytest.mark.parametrize(
        ("header", "recorded"), [("1", REFUSED), (None, []), ("0", [])]
    )
    def test_an_account_made_with_no_form(self, token, header, recorded):
        response = token(header, email=NEW, email_verified=True)

        assert response.status_code == status.HTTP_200_OK, response.json()
        account = UserAccount.objects.get(email=NEW)
        assert account.marketing_opted_out_at is None
        assert account.recorded_marketing_refusal is bool(recorded)
        assert refusals() == recorded

    def test_signing_in_to_the_account_records_nothing(self, token):
        token(None, email=NEW, email_verified=True)

        response = token("1", email=NEW, email_verified=True)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert refusals() == []

    def test_an_account_of_another_sign_up_records_nothing(self, token):
        """The provider's verified address opens the account that has it."""
        owner = UserAccountFactory(num_addresses=0, email=NEW)
        EmailAddress.objects.create(
            user=owner, email=NEW, verified=True, primary=True
        )

        response = token("1", email=NEW, email_verified=True)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert UserAccount.objects.filter(email=NEW).count() == 1
        assert refusals() == []

    @pytest.mark.parametrize(
        ("header", "extra", "recorded"),
        [
            ("1", {}, REFUSED),
            (None, {"marketing_opt_out": True}, REFUSED),
            ("1", {"marketing_opt_out": True}, REFUSED),
            (None, {}, []),
        ],
        ids=["header", "field", "both", "neither"],
    )
    def test_an_account_finished_by_form(self, token, header, extra, recorded):
        """The provider gives no address: the visitor types one, and that
        second request is the sign-up."""
        pending = token("1")
        assert pending.status_code == status.HTTP_401_UNAUTHORIZED
        assert refusals() == []

        response = _post(
            "socialaccount:provider_signup",
            {"email": NEW, **extra},
            X_Session_Token=pending.json()["meta"]["session_token"],
            **_refusing(header),
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        enter_code(pending, NEW)
        assert UserAccount.objects.filter(email=NEW).exists()
        assert refusals() == recorded

    def test_the_providers_callback(self, monkeypatch):
        """The request that creates the account is the callback."""
        monkeypatch.setattr(
            GoogleOAuth2Adapter,
            "get_access_token_data",
            lambda *args, **kwargs: {"access_token": "granted"},
        )
        monkeypatch.setattr(
            GoogleOAuth2Adapter,
            "complete_login",
            lambda adapter, request, *args, **kwargs: (
                adapter.get_provider().sociallogin_from_response(
                    request,
                    {
                        "sub": "google-user-1",
                        "email": NEW,
                        "email_verified": True,
                    },
                )
            ),
        )
        browser = Client()
        redirect = browser.post(reverse("google_login"))
        assert redirect.status_code == status.HTTP_302_FOUND
        [state] = parse_qs(urlsplit(redirect["Location"]).query)["state"]

        response = browser.get(
            reverse("google_callback"),
            {"code": "granted", "state": state},
            headers={"X-Marketing-Opt-Out": "1"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert UserAccount.objects.filter(email=NEW).exists()
        assert refusals() == REFUSED

    def test_a_sign_up_that_fails_after_it_takes_it_along(self, token):
        """The provider's token view runs in no transaction of the request:
        the account's own holds both."""
        written = []

        def record_then_fail(request, user):
            record_marketing_refusal(request, user)
            written.extend(refusals())
            raise RuntimeError("the sign-up failed")

        with patch(
            "user.adapter.record_marketing_refusal",
            side_effect=record_then_fail,
        ):
            response = token("1", email=NEW, email_verified=True)

        assert written == REFUSED
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert not UserAccount.objects.filter(email=NEW).exists()
        assert refusals() == []
