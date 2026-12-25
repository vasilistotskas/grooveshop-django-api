"""The address of a sign-up corrected while its code is pending
(``user.signup_address``, ``user.kept_signup``): the same answers and page
whichever address the sign-up began with, and an account at the end."""

from __future__ import annotations

import json
import re

import pytest
from allauth.account.internal.flows.email_verification_by_code import (
    EMAIL_VERIFICATION_CODE_SESSION_KEY,
)
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import translation
from rest_framework import status

from emails import optout
from emails.models import EmailOptOut
from loyalty import referrals
from loyalty.models import Referral
from tests.utils.referrals import referrals_on, shopper
from user.factories.account import UserAccountFactory
from user.kept_signup import KEPT_SIGNUP
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"
#: The address the sign-up begins with: free, or an account's.
TYPED = {"free": "typed@example.com", "held": "holder@example.com"}
RIGHT = {"free": "right@example.com", "held": "other.holder@example.com"}


@pytest.fixture(params=["free", "held"])
def typed(request, holders) -> str:
    return TYPED[request.param]


@pytest.fixture
def holders():
    """The accounts that hold an address already."""
    accounts = []
    for email in (TYPED["held"], RIGHT["held"]):
        account = UserAccountFactory(email=email, num_addresses=0)
        EmailAddress.objects.create(
            user=account, email=email, verified=True, primary=True
        )
        accounts.append(account)
    return accounts


def _call(path, body, *, token=None, **headers):
    if token is not None:
        headers["X-Session-Token"] = token
    # The waits between two mails and the limits per address of the caller.
    cache.clear()
    return Client().post(
        f"{BASE}{path}",
        data=json.dumps(body),
        content_type="application/json",
        headers=headers,
    )


def _sign_up(email, **headers) -> str:
    response = _call(
        "/auth/signup", {"email": email, "password": PASSWORD}, **headers
    )
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    return response.json()["meta"]["session_token"]


def _correct(token, email):
    mail.outbox.clear()
    return _call("/account/email", {"email": email}, token=token)


def _code() -> str:
    match = re.search(r"\b(\d{6})\b", mail.outbox[-1].body)
    assert match, mail.outbox[-1].body
    return match.group(1)


def _confirm(token):
    return _call("/auth/email/verify", {"key": _code()}, token=token)


def _account(email) -> UserAccount:
    address = EmailAddress.objects.get(email=email)
    assert (address.verified, address.primary) == (True, True)
    return address.user


class TestTheAnswers:
    def test_any_address_is_taken_twice(self, typed):
        token = _sign_up(typed)

        for right in (RIGHT["held"], RIGHT["free"]):
            response = _correct(token, right)

            assert (response.status_code, response.json()) == (
                status.HTTP_200_OK,
                {
                    "status": 200,
                    "data": [
                        {"email": right, "verified": False, "primary": False}
                    ],
                },
            )
        assert (
            _correct(token, "third@example.com").status_code
            == status.HTTP_409_CONFLICT
        )

    def test_a_mail_goes_to_the_address(self, typed):
        token = _sign_up(typed)
        with translation.override("el"):
            _correct(token, RIGHT["held"])
            assert [(m.to, m.subject) for m in mail.outbox] == [
                ([RIGHT["held"]], "Έχετε ήδη λογαριασμό")
            ]
            _correct(token, RIGHT["free"])
            assert [(m.to, m.subject) for m in mail.outbox] == [
                (
                    [RIGHT["free"]],
                    "Παρακαλούμε επιβεβαιώστε τη διεύθυνση email σας",
                )
            ]

    def test_the_same_address_again_is_refused(self, typed):
        response = _correct(_sign_up(typed), typed)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert [e["code"] for e in response.json()["errors"]] == [
            "same_as_current"
        ]

    def test_ten_calls_a_minute(self, typed):
        token = _sign_up(typed)
        cache.clear()
        client = Client()

        answers = [
            client.post(
                f"{BASE}/account/email",
                data=json.dumps({"email": "no address"}),
                content_type="application/json",
                headers={"X-Session-Token": token},
            ).status_code
            for _ in range(11)
        ]

        assert answers == [status.HTTP_400_BAD_REQUEST] * 10 + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]

    def test_a_visitor_with_no_sign_up_is_refused(self):
        assert (
            _call("/account/email", {"email": RIGHT["free"]}).status_code
            == status.HTTP_409_CONFLICT
        )


class TestTheAccount:
    def test_it_is_made_as_asked_for(self, typed, holders):
        token = _sign_up(typed)
        _correct(token, RIGHT["free"])

        confirmed = _confirm(token)

        assert confirmed.status_code == status.HTTP_200_OK, confirmed.json()
        body = confirmed.json()
        assert body["data"]["user"]["email"] == RIGHT["free"]
        assert body["meta"]["signed_up"] is True
        account = _account(RIGHT["free"])
        assert account.email == RIGHT["free"]
        assert account.username.startswith(typed.partition("@")[0])
        signed_in = _call(
            "/auth/login", {"email": RIGHT["free"], "password": PASSWORD}
        )
        assert signed_in.status_code == status.HTTP_200_OK
        assert UserAccount.objects.count() == len(holders) + 1

    def test_no_code_opens_the_account_of_an_address(self, typed, holders):
        token = _sign_up(typed)
        _correct(token, RIGHT["held"])

        answer = _call("/auth/email/verify", {"key": "000000"}, token=token)

        assert answer.status_code == status.HTTP_400_BAD_REQUEST
        assert [e["code"] for e in answer.json()["errors"]] == [
            "incorrect_code"
        ]

    def test_it_keeps_what_the_sign_up_was_read_for(self, typed):
        referrals_on()
        referrer = shopper("referrer@example.com")
        signed_up = _call(
            "/auth/signup",
            {"email": typed, "password": PASSWORD, "marketing_opt_out": True},
            **{"X-Referral-Code": referrals.code_for(referrer)},
        )
        token = signed_up.json()["meta"]["session_token"]
        _correct(token, RIGHT["free"])
        _confirm(token)

        account = _account(RIGHT["free"])
        assert Referral.objects.get(friend=account).referrer_id == referrer.pk
        # The refusal goes by the address, and is noted on the account too.
        assert list(
            EmailOptOut.objects.filter(
                address_hash=optout.address_hash(RIGHT["free"])
            ).values_list("source", flat=True)
        ) == [EmailOptOut.Source.SIGNUP]

    def test_a_passkey_sign_up_goes_on_to_its_passkey(self, typed):
        started = _call("/auth/webauthn/signup", {"email": typed})
        token = started.json()["meta"]["session_token"]
        assert _correct(token, RIGHT["free"]).status_code == status.HTTP_200_OK

        confirmed = _confirm(token)

        assert confirmed.status_code == status.HTTP_401_UNAUTHORIZED
        assert [
            flow["id"]
            for flow in confirmed.json()["data"]["flows"]
            if flow.get("is_pending")
        ] == ["mfa_signup_webauthn"]
        options = Client().get(
            f"{BASE}/auth/webauthn/signup", headers={"X-Session-Token": token}
        )
        assert options.status_code == status.HTTP_200_OK
        assert not _account(RIGHT["free"]).has_usable_password()

    def test_a_mail_refused_by_its_limit_makes_nothing(self, typed, holders):
        """A second mail to one address inside the wait is refused; the
        sign-up is as it was, and can be corrected after it."""
        token = _sign_up(typed)
        _correct(_sign_up("someone@example.com"), RIGHT["free"])
        # That other sign-up gives the address up again.
        EmailAddress.objects.filter(email=RIGHT["free"]).delete()
        UserAccount.objects.filter(email=RIGHT["free"]).delete()
        before = UserAccount.objects.count()

        refused = Client().post(
            f"{BASE}/account/email",
            data=json.dumps({"email": RIGHT["free"]}),
            content_type="application/json",
            headers={"X-Session-Token": token},
        )

        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert UserAccount.objects.count() == before
        assert _correct(token, RIGHT["free"]).status_code == status.HTTP_200_OK
        assert _confirm(token).status_code == status.HTTP_200_OK


class TestAProvider:
    @pytest.fixture
    def google(self, settings, monkeypatch):
        settings.SOCIALACCOUNT_PROVIDERS = {
            **settings.SOCIALACCOUNT_PROVIDERS,
            "google": {
                **settings.SOCIALACCOUNT_PROVIDERS["google"],
                "APP": {"client_id": "test-client", "secret": "test-secret"},
            },
        }

        def token(**identity) -> str:
            def verified(provider, request, token):
                return provider.sociallogin_from_response(
                    request, {"sub": "google-user-1", **identity}
                )

            monkeypatch.setattr(GoogleProvider, "verify_token", verified)
            response = _call(
                "/auth/provider/token",
                {
                    "provider": "google",
                    "process": "login",
                    "token": {"client_id": "test-client", "id_token": "signed"},
                },
            )
            assert response.status_code == status.HTTP_401_UNAUTHORIZED
            return response.json()["meta"]["session_token"]

        return token

    def _corrected(self, token) -> None:
        response = _correct(token, RIGHT["free"])
        assert response.status_code == status.HTTP_200_OK, response.json()
        confirmed = _confirm(token)
        assert confirmed.status_code == status.HTTP_200_OK, confirmed.json()
        account = _account(RIGHT["free"])
        assert list(
            SocialAccount.objects.values_list("user_id", "provider", "uid")
        ) == [(account.pk, "google", "google-user-1")]

    def test_that_gives_an_unproven_address(self, typed, google):
        self._corrected(google(email=typed, email_verified=False))

    def test_that_gives_none(self, typed, google):
        token = google()
        typed_in = _call("/auth/provider/signup", {"email": typed}, token=token)
        assert typed_in.status_code == status.HTTP_401_UNAUTHORIZED

        self._corrected(token)

    def test_whose_account_signed_up_since(self, holders, google):
        """The same person finished the sign-up elsewhere."""
        token = google(email=TYPED["held"], email_verified=False)
        SocialAccount.objects.create(
            user=holders[1], provider="google", uid="google-user-1"
        )

        assert (
            _correct(token, RIGHT["free"]).status_code
            == status.HTTP_409_CONFLICT
        )


class TestThePage:
    @pytest.fixture
    def visitor(self, typed) -> Client:
        client = Client()
        cache.clear()
        response = client.post(
            f"{reverse('account_signup')}?next=/identity/o/authorize",
            {"email": typed, "password1": PASSWORD, "password2": PASSWORD},
        )
        assert response.status_code == status.HTTP_302_FOUND
        return client

    def _html(self, client, email) -> str:
        """The code page, which names *email* and nothing else of its own."""
        response = client.get(reverse("account_email_verification_sent"))
        assert response.status_code == status.HTTP_200_OK
        html = response.content.decode()
        assert email in html
        html = re.sub(r'name="csrfmiddlewaretoken" value="\w+"', "", html)
        return html.replace(email, "ADDRESS")

    def _change(self, client, email):
        cache.clear()
        mail.outbox.clear()
        response = client.post(
            reverse("account_email_verification_sent"),
            {"action": "change", "email": email},
        )
        assert response.status_code == status.HTTP_302_FOUND

    def test_it_offers_two_corrections_and_makes_the_account(
        self, visitor, typed
    ):
        assert 'value="change"' in self._html(visitor, typed)
        self._change(visitor, RIGHT["held"])
        assert 'value="change"' in self._html(visitor, RIGHT["held"])
        self._change(visitor, RIGHT["free"])
        assert 'value="change"' not in self._html(visitor, RIGHT["free"])

        confirmed = visitor.post(
            reverse("account_email_verification_sent"), {"code": _code()}
        )

        assert confirmed.status_code == status.HTTP_302_FOUND
        assert confirmed["Location"] == "/identity/o/authorize"
        account = _account(RIGHT["free"])
        assert visitor.session["_auth_user_id"] == str(account.pk)

    def test_one_page_for_every_sign_up(self, holders):
        pages = []
        for typed in TYPED.values():
            client = Client()
            cache.clear()
            client.post(
                reverse("account_signup"),
                {"email": typed, "password1": PASSWORD, "password2": PASSWORD},
            )
            steps = [self._html(client, typed)]
            for right in RIGHT.values():
                self._change(client, right)
                steps.append(self._html(client, right))
            pages.append(steps)
            # Free for the next one.
            UserAccount.objects.filter(email=RIGHT["free"]).delete()

        assert pages[0] == pages[1]


def test_only_the_hash_of_the_password_is_kept(holders):
    client = Client()
    client.post(
        reverse("account_signup"),
        {"email": TYPED["held"], "password1": PASSWORD, "password2": PASSWORD},
    )

    state = client.session[EMAIL_VERIFICATION_CODE_SESSION_KEY]
    assert set(state[KEPT_SIGNUP]) == {
        "email",
        "headers",
        "marketing_opt_out",
        "by_passkey",
        "password",
        "redirect_url",
    }
    assert PASSWORD not in json.dumps(dict(client.session.items()))
    assert UserAccount(password=state[KEPT_SIGNUP]["password"]).check_password(
        PASSWORD
    )
