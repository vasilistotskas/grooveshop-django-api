"""A sign-up waits for the code mailed to its address, and its account is made
when the code is entered (``user.kept_signup``, ``user.signup_views``)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from functools import partial
from inspect import getsource
from types import SimpleNamespace

import pytest
from allauth.account.internal.flows.signup import complete_signup
from allauth.account.models import EmailAddress
from allauth.account.signals import user_signed_up
from allauth.core.context import request_context
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.google.provider import GoogleProvider
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.storage import default_storage
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework import status

from core import cache_backend
from core.session_store import SessionStore
from emails import optout
from emails.models import EmailOptOut
from loyalty import referrals
from loyalty.models import Referral
from tests.utils.concurrency import race
from tests.utils.kept_signups import end_waits, kept
from tests.utils.referrals import referrals_on, shopper
from user import kept_signup
from user.factories.account import UserAccountFactory
from user.kept_signup import KEPT_PREFIX, KEPT_SIGNUP, LONGEST_KEPT
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"
#: The address a sign-up begins with, and one it is corrected to: free, or an
#: account's.
TYPED = {"free": "typed@example.com", "held": "holder@example.com"}
RIGHT = {"free": "right@example.com", "held": "owner@example.com"}
CODE_MAIL = "Παρακαλούμε επιβεβαιώστε τη διεύθυνση email σας"
ACCOUNT_MAIL = "Έχετε ήδη λογαριασμό"


def _held(email, password=None) -> UserAccount:
    account = UserAccountFactory(
        email=email,
        num_addresses=0,
        **({"plain_password": password} if password else {}),
    )
    EmailAddress.objects.create(
        user=account, email=email, verified=True, primary=True
    )
    return account


@pytest.fixture
def holders():
    """The accounts that hold an address already."""
    return [_held(email) for email in (TYPED["held"], RIGHT["held"])]


@pytest.fixture(params=["free", "held"])
def typed(request, holders) -> str:
    return TYPED[request.param]


def _call(path, body, *, token=None, **headers):
    if token is not None:
        headers["X-Session-Token"] = token
    end_waits()
    return Client().post(
        f"{BASE}{path}",
        data=json.dumps(body),
        content_type="application/json",
        headers=headers,
    )


def _session(token):
    return Client().get(
        f"{BASE}/auth/session", headers={"X-Session-Token": token}
    )


def _sign_up(email, **headers) -> str:
    mail.outbox.clear()
    response = _call(
        "/auth/signup", {"email": email, "password": PASSWORD}, **headers
    )
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    return response.json()["meta"]["session_token"]


def _correct(token, email, **headers):
    mail.outbox.clear()
    return _call("/account/email", {"email": email}, token=token, **headers)


def _resend(token):
    mail.outbox.clear()
    return _call("/auth/email/verify/resend", {}, token=token)


def _code() -> str:
    match = re.search(r"\b(\d{6})\b", mail.outbox[-1].body)
    assert match, mail.outbox[-1].body
    return match.group(1)


def _confirm(token, code=None):
    return _call("/auth/email/verify", {"key": code or _code()}, token=token)


def _mails() -> list[tuple[list[str], str]]:
    return [(message.to, str(message.subject)) for message in mail.outbox]


def _codes(response) -> list[str]:
    return [error["code"] for error in response.json()["errors"]]


def _pending(response) -> list[str]:
    return [
        flow["id"]
        for flow in response.json()["data"]["flows"]
        if flow.get("is_pending")
    ]


def _account(email) -> UserAccount:
    address = EmailAddress.objects.get(email=email)
    assert (address.verified, address.primary) == (True, True)
    return address.user


class TestBeforeTheCode:
    def test_nothing_is_made(self, typed, holders):
        accounts = UserAccount.objects.count()

        token = _sign_up(typed)
        _correct(token, RIGHT["held"])
        _resend(token)
        _correct(token, RIGHT["free"])

        assert UserAccount.objects.count() == accounts
        assert not EmailAddress.objects.filter(
            email__in=(TYPED["free"], RIGHT["free"])
        ).exists()
        assert len(kept()) == 1

    def test_every_step_answers_alike(self, holders):
        """Whichever address it began with and is corrected to."""

        def story(typed, right):
            answers = [
                _call("/auth/signup", {"email": typed, "password": PASSWORD})
            ]
            token = answers[0].json()["meta"]["session_token"]
            answers += [
                _session(token),
                _resend(token),
                _call(
                    "/auth/login",
                    {"email": typed, "password": PASSWORD},
                ),
                _call("/auth/password/request", {"email": typed}),
                _call("/auth/code/request", {"email": typed}),
                _confirm(token, "000000"),
                _correct(token, right),
                _correct(token, right),
                _correct(token, "third@example.com"),
                _correct(token, "fourth@example.com"),
                _resend(token),
                _resend(token),
                _resend(token),
                _session(token),
            ]
            seen = []
            for answer in answers:
                text = answer.content.decode()
                for own, name in ((typed, "TYPED"), (right, "RIGHT")):
                    text = text.replace(own, name)
                text = re.sub(r'"session_token": "\w+"', "", text)
                seen.append((answer.status_code, text))
            return seen

        stories = [
            story(typed, right)
            for typed in TYPED.values()
            for right in RIGHT.values()
        ]

        assert [code for code, _body in stories[0]] == [
            401, 401, 200, 400, 200, 401, 400, 200, 400, 200, 409, 200, 200,
            409, 401,
        ]  # fmt: skip
        assert stories[1:] == [stories[0]] * 3

    def test_the_mail_says_which(self, typed):
        token = _sign_up(typed)
        first = {TYPED["free"]: CODE_MAIL, TYPED["held"]: ACCOUNT_MAIL}[typed]
        assert _mails() == [([typed], first)]

        _correct(token, RIGHT["held"])
        assert _mails() == [([RIGHT["held"]], ACCOUNT_MAIL)]
        _resend(token)
        assert _mails() == []
        _correct(token, RIGHT["free"])
        assert _mails() == [([RIGHT["free"]], CODE_MAIL)]
        _resend(token)
        assert _mails() == [([RIGHT["free"]], CODE_MAIL)]

    def test_the_mail_names_no_account(self):
        _sign_up(TYPED["free"], **{"X-Language": "en"})

        [message] = mail.outbox
        html = message.alternatives[0][0]
        for body in (message.body, html):
            text = " ".join(body.split())
            assert (
                "somebody is creating an account with your email address on"
                in text.replace("&#x27;", "'")
            )
            assert "to their account" not in text

    def test_it_can_go_back_to_the_first_address(self):
        _held(RIGHT["held"])
        token = _sign_up(TYPED["free"])
        _correct(token, RIGHT["held"])

        _correct(token, TYPED["free"])

        assert _confirm(token).status_code == status.HTTP_200_OK
        assert _account(TYPED["free"]).email == TYPED["free"]

    def test_the_same_address_again_is_refused(self, typed):
        response = _correct(_sign_up(typed), typed)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _codes(response) == ["same_as_current"]

    def test_ten_corrections_a_minute(self, typed):
        token = _sign_up(typed)
        end_waits()

        answers = [
            Client()
            .post(
                f"{BASE}/account/email",
                data=json.dumps({"email": "no address"}),
                content_type="application/json",
                headers={"X-Session-Token": token},
            )
            .status_code
            for _ in range(11)
        ]

        assert answers == [status.HTTP_400_BAD_REQUEST] * 10 + [
            status.HTTP_429_TOO_MANY_REQUESTS
        ]

    def test_a_second_mail_inside_the_wait_is_refused(self, typed):
        """The sign-up is as it was, and goes on after the wait."""
        token = _sign_up(typed)
        _sign_up(RIGHT["free"])  # another visitor's, a moment ago
        accounts = UserAccount.objects.count()

        refused = Client().post(
            f"{BASE}/account/email",
            data=json.dumps({"email": RIGHT["free"]}),
            content_type="application/json",
            headers={"X-Session-Token": token},
        )

        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert UserAccount.objects.count() == accounts
        assert _correct(token, RIGHT["free"]).status_code == 200
        assert _confirm(token).status_code == status.HTTP_200_OK

    def test_without_redis_it_is_not_accepted(self, monkeypatch):
        def away(self, key, *args, **kwargs):
            if KEPT_PREFIX in key:
                raise cache_backend.REDIS_UNAVAILABLE[0]("away")
            return real(self, key, *args, **kwargs)

        real = cache_backend.CustomCache.set
        monkeypatch.setattr(cache_backend.CustomCache, "set", away)

        response = _call(
            "/auth/signup", {"email": TYPED["free"], "password": PASSWORD}
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


class TestHowLongItIsKept:
    @pytest.fixture
    def clock(self, monkeypatch):
        now = SimpleNamespace(at=time.time())
        monkeypatch.setattr(time, "time", lambda: now.at)
        return now

    def test_as_long_as_its_code(self, settings):
        token = _sign_up(TYPED["free"])
        [key] = kept()
        redis = cache._cache.get_client()
        limit = settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_TIMEOUT

        assert limit - 5 < redis.ttl(key) <= limit
        redis.expire(key, 10)
        _confirm(token, "000000")
        assert limit - 5 < redis.ttl(key) <= limit
        redis.expire(key, 10)
        _resend(token)
        assert limit - 5 < redis.ttl(key) <= limit

    def test_an_attempt_gives_it_no_more_time(self, clock):
        token = _sign_up(TYPED["free"])
        clock.at += 200
        _confirm(token, "000000")

        [key] = kept()
        assert cache._cache.get_client().ttl(key) <= 100

    def test_then_it_is_over(self, clock):
        token = _sign_up(TYPED["free"])
        code = _code()
        clock.at += 301

        assert _confirm(token, code).status_code == status.HTTP_409_CONFLICT
        assert kept() == []
        assert _pending(_session(token)) == []
        assert not UserAccount.objects.exists()

    def test_gone_from_redis_it_is_over(self):
        token = _sign_up(TYPED["free"])
        code = _code()
        cache.delete_raw_keys(kept())

        for answer in (
            _confirm(token, code),
            _resend(token),
            _correct(token, RIGHT["free"]),
        ):
            assert answer.status_code == status.HTTP_409_CONFLICT
        assert _pending(_session(token)) == []

    def test_the_session_holds_a_name_alone(self, typed):
        _sign_up(typed, **{"X-Referral-Code": "FRIEND"})

        [session] = Session.objects.all()
        data = session.get_decoded()
        text = json.dumps(data)
        assert data[KEPT_SIGNUP] in kept()[0]
        assert typed not in text
        assert "FRIEND" not in text
        assert data["account_login"]["user_pk"] is None
        assert data["account_login"]["email"] is None

    @pytest.mark.parametrize(
        ("length", "is_kept"),
        [(LONGEST_KEPT, True), (LONGEST_KEPT + 1, False)],
    )
    def test_a_longer_value_is_not_kept(self, length, is_kept):
        """The sign-up goes on without it."""
        code = "c" * length
        page = "/" + "p" * (length - 1)
        client = Client()
        response = client.post(
            f"{reverse('account_signup')}?next={page}",
            {
                "email": TYPED["free"],
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
            headers={"X-Referral-Code": code},
        )

        assert response.status_code == status.HTTP_302_FOUND
        state = cache.get(KEPT_PREFIX + client.session[KEPT_SIGNUP])
        asked = state["asked"]
        assert asked["meta"].get("HTTP_X_REFERRAL_CODE") == (
            code if is_kept else None
        )
        assert asked["redirect_url"] == (page if is_kept else None)

    def test_the_password_is_kept_as_its_hash(self):
        _sign_up(TYPED["free"])

        state = cache.get(KEPT_PREFIX + kept()[0].partition(KEPT_PREFIX)[2])
        assert PASSWORD not in json.dumps(state)
        assert UserAccount(password=state["asked"]["password"]).check_password(
            PASSWORD
        )

    def test_a_later_sign_up_takes_its_place(self):
        """Two tabs of one browser."""
        token = _sign_up(TYPED["free"])
        first = _code()
        mail.outbox.clear()
        _call(
            "/auth/signup",
            {"email": RIGHT["free"], "password": PASSWORD},
            token=token,
        )

        assert len(kept()) == 1
        assert _confirm(token).status_code == status.HTTP_200_OK
        assert first != _code()
        assert list(UserAccount.objects.values_list("email", flat=True)) == [
            RIGHT["free"]
        ]

    def test_three_wrong_codes_end_it(self, typed):
        token = _sign_up(typed)

        answers = [_confirm(token, "000000").status_code for _ in range(4)]

        assert answers == [400, 400, 400, 409]
        assert kept() == []


class TestTheAccount:
    def test_it_is_made_with_its_code(self, typed, holders):
        token = _sign_up(typed)
        _correct(token, RIGHT["free"])

        confirmed = _confirm(token)

        assert confirmed.status_code == status.HTTP_200_OK, confirmed.json()
        body = confirmed.json()
        assert body["data"]["user"]["email"] == RIGHT["free"]
        assert body["meta"]["signed_up"] is True
        account = _account(RIGHT["free"])
        assert account.email == RIGHT["free"]
        assert account.username.startswith("right")
        assert UserAccount.objects.count() == len(holders) + 1
        assert kept() == []
        signed_in = _call(
            "/auth/login", {"email": RIGHT["free"], "password": PASSWORD}
        )
        assert signed_in.status_code == status.HTTP_200_OK

    def test_no_code_opens_the_account_of_an_address(self, typed):
        token = _sign_up(typed)
        _correct(token, RIGHT["held"])

        answer = _confirm(token, "000000")

        assert answer.status_code == status.HTTP_400_BAD_REQUEST
        assert _codes(answer) == ["incorrect_code"]

    def test_one_address_twice(self):
        """Two browsers: the first code entered makes the account."""
        first = _sign_up(TYPED["free"])
        first_code = _code()
        second = _sign_up(TYPED["free"])
        second_code = _code()

        assert _confirm(second, second_code).status_code == 200
        late = _confirm(first, first_code)

        assert late.status_code == status.HTTP_400_BAD_REQUEST
        assert _codes(late) == ["email_taken"]
        assert UserAccount.objects.count() == 1

    def test_an_account_staff_made_meanwhile_keeps_the_address(self):
        """Unproven, and it has the address all the same."""
        token = _sign_up(TYPED["free"])
        code = _code()
        UserAccountFactory(email=TYPED["free"], num_addresses=0)

        late = _confirm(token, code)

        assert late.status_code == status.HTTP_400_BAD_REQUEST
        assert _codes(late) == ["email_taken"]
        assert UserAccount.objects.count() == 1

    def test_it_keeps_what_the_sign_up_was_read_for(self, typed):
        referrals_on()
        referrer = shopper("referrer@example.com")
        mail.outbox.clear()
        signed_up = _call(
            "/auth/signup",
            {"email": typed, "password": PASSWORD, "marketing_opt_out": True},
            **{
                "X-Referral-Code": referrals.code_for(referrer),
                "X-Language": "en",
            },
        )
        token = signed_up.json()["meta"]["session_token"]
        _correct(token, RIGHT["free"], **{"X-Language": "el"})
        assert _mails() == [
            ([RIGHT["free"]], "Please confirm your email address")
        ]
        _call(
            "/auth/email/verify",
            {"key": _code()},
            token=token,
            **{"X-Language": "el", "X-Referral-Code": "ANOTHER"},
        )

        account = _account(RIGHT["free"])
        assert account.language_code == "en"
        assert Referral.objects.get(friend=account).referrer_id == referrer.pk
        assert list(
            EmailOptOut.objects.values_list("address_hash", "source")
        ) == [(optout.address_hash(RIGHT["free"]), EmailOptOut.Source.SIGNUP)]

    @pytest.mark.parametrize("consent", ["granted", "denied"])
    def test_the_receivers_read_the_sign_ups_own_request(self, consent):
        seen = []

        def receiver(sender, request, user, **kwargs):
            seen.append(
                (
                    user.email,
                    request.headers.get("X-Consent-Ads"),
                    request.headers.get("X-Meta-Event-Id"),
                )
            )

        event = hashlib.md5(b"event").hexdigest()
        user_signed_up.connect(receiver)
        try:
            token = _sign_up(
                TYPED["free"],
                **{"X-Consent-Ads": consent, "X-Meta-Event-Id": event},
            )
            assert seen == []
            _confirm(token)
        finally:
            user_signed_up.disconnect(receiver)

        assert seen == [
            (TYPED["free"], "granted", event)
            if consent == "granted"
            else (TYPED["free"], None, None)
        ]

    def test_a_passkey_sign_up_goes_on_to_its_passkey(self, typed):
        started = _call("/auth/webauthn/signup", {"email": typed})
        token = started.json()["meta"]["session_token"]
        assert _pending(started) == ["verify_email"]
        _correct(token, RIGHT["free"])

        confirmed = _confirm(token)

        assert confirmed.status_code == status.HTTP_401_UNAUTHORIZED
        assert _pending(confirmed) == ["mfa_signup_webauthn"]
        options = Client().get(
            f"{BASE}/auth/webauthn/signup", headers={"X-Session-Token": token}
        )
        assert options.status_code == status.HTTP_200_OK
        assert not _account(RIGHT["free"]).has_usable_password()

    def test_it_leaves_another_sign_in_of_the_session_alone(self):
        member = _held("member@example.com", PASSWORD)
        TOTP.activate(member, generate_totp_secret())
        token = _sign_up(TYPED["free"])
        code = _code()
        waiting = _call(
            "/auth/login",
            {"email": member.email, "password": PASSWORD},
            token=token,
        )
        assert _pending(waiting) == ["mfa_authenticate"]

        assert _confirm(token, code).status_code == status.HTTP_409_CONFLICT
        assert _pending(_session(token)) == ["mfa_authenticate"]


class TestAnUnprovenAccountThatExists:
    """From before, or made by staff: allauth's own path."""

    @pytest.fixture
    def token(self):
        account = UserAccountFactory(
            email=TYPED["free"], num_addresses=0, plain_password=PASSWORD
        )
        account.last_login = None
        account.save()
        EmailAddress.objects.create(
            user=account, email=account.email, verified=False, primary=True
        )
        mail.outbox.clear()
        response = _call(
            "/auth/login", {"email": account.email, "password": PASSWORD}
        )
        assert _pending(response) == ["verify_email"]
        return response.json()["meta"]["session_token"]

    def test_it_proves_its_address(self, token):
        assert _confirm(token).status_code == status.HTTP_200_OK
        assert _account(TYPED["free"])

    @pytest.mark.parametrize("right", ["free", "held"])
    def test_it_corrects_its_address(self, token, right):
        _held(RIGHT["held"])

        response = _correct(token, RIGHT[right])

        assert response.json() == {
            "status": 200,
            "data": [
                {"email": RIGHT[right], "verified": False, "primary": False}
            ],
        }

    def test_its_address_counts_as_held(self, token):
        _sign_up(TYPED["free"])

        assert _mails() == [([TYPED["free"]], ACCOUNT_MAIL)]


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


class TestThePage:
    CODE_PAGE = "account_email_verification_sent"

    def _visitor(self, email) -> Client:
        client = Client()
        end_waits()
        mail.outbox.clear()
        response = client.post(
            f"{reverse('account_signup')}?next=/identity/o/authorize",
            {"email": email, "password1": PASSWORD, "password2": PASSWORD},
        )
        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"].startswith(reverse(self.CODE_PAGE))
        return client

    def _html(self, client, email) -> str:
        """The code page, which names *email* and nothing else of its own."""
        response = client.get(reverse(self.CODE_PAGE))
        assert response.status_code == status.HTTP_200_OK
        html = response.content.decode()
        assert email in html
        html = re.sub(r'name="csrfmiddlewaretoken" value="\w+"', "", html)
        return html.replace(email, "ADDRESS")

    def _post(self, client, **data):
        end_waits()
        mail.outbox.clear()
        return client.post(reverse(self.CODE_PAGE), data)

    def test_it_takes_two_corrections_and_makes_the_account(self, typed):
        visitor = self._visitor(typed)
        assert 'value="change"' in self._html(visitor, typed)
        self._post(visitor, action="change", email=RIGHT["held"])
        assert 'value="change"' in self._html(visitor, RIGHT["held"])
        self._post(visitor, action="change", email=RIGHT["free"])
        assert 'value="change"' not in self._html(visitor, RIGHT["free"])
        self._post(visitor, action="resend")

        confirmed = visitor.post(reverse(self.CODE_PAGE), {"code": _code()})

        assert confirmed.status_code == status.HTTP_302_FOUND
        assert confirmed["Location"] == "/identity/o/authorize"
        account = _account(RIGHT["free"])
        assert visitor.session["_auth_user_id"] == str(account.pk)

    def test_one_page_for_every_sign_up(self, holders):
        pages = []
        for typed in TYPED.values():
            client = self._visitor(typed)
            steps = [self._html(client, typed)]
            steps.append(
                self._post(client, code="000000")
                .content.decode()
                .replace(typed, "ADDRESS")
            )
            for right in RIGHT.values():
                self._post(client, action="change", email=right)
                steps.append(self._html(client, right))
            pages.append(
                [
                    re.sub(r'middlewaretoken" value="\w+"', "", step)
                    for step in steps
                ]
            )

        assert pages[0] == pages[1]

    def test_a_filled_honeypot_keeps_nothing(self):
        client = Client()
        client.post(
            reverse("account_signup"),
            {
                "email": TYPED["free"],
                "password1": PASSWORD,
                "password2": PASSWORD,
                "email_confirm": "bot@example.com",
            },
        )

        assert kept() == []
        assert mail.outbox == []


class TestAtTheSameMoment:
    """Real transactions, each on a connection of its own."""

    @staticmethod
    def _at_once(*calls) -> list:
        schema = connection.schema_name
        waiting = list(calls)

        def one():
            call = waiting.pop()
            with schema_context(schema):
                return call()

        answers, failures = race(one, workers=len(calls))
        assert failures == []
        return answers

    @pytest.mark.django_db(transaction=True)
    def test_one_code_entered_twice_makes_one_account(self):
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

        answers = self._at_once(enter, enter)

        assert sorted(answer.status_code for answer in answers) == [
            status.HTTP_200_OK,
            status.HTTP_409_CONFLICT,
        ]
        assert UserAccount.objects.count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_a_code_and_a_provider_make_one_account(
        self, settings, monkeypatch
    ):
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

        answers = self._at_once(
            enter,
            lambda: google(email=TYPED["free"], email_verified=True),
        )

        assert max(answer.status_code for answer in answers) < 500
        assert UserAccount.objects.count() == 1
        assert SocialAccount.objects.count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_two_sign_ups_of_one_address_make_one_account(self):
        entries = []
        for _ in range(2):
            token = _sign_up(TYPED["free"])
            entries.append((token, _code()))
        end_waits()

        def enter(token, code):
            return Client().post(
                f"{BASE}/auth/email/verify",
                data=json.dumps({"key": code}),
                content_type="application/json",
                headers={"X-Session-Token": token},
            )

        answers = self._at_once(*(partial(enter, *each) for each in entries))

        assert sorted(answer.status_code for answer in answers) == [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]
        [late] = [a for a in answers if a.status_code == 400]
        assert _codes(late) == ["email_taken"]
        assert UserAccount.objects.count() == 1


def test_allauth_completes_a_sign_up_as_we_do():
    """``KeptSignup._sign_in_goes_on`` does these steps for an account made
    later. When this fails, read what allauth changed there and follow it."""
    source = " ".join(getsource(complete_signup).split())

    assert (
        hashlib.sha256(source.encode()).hexdigest()
        == "aec7196db4d78cc90346da2ad4981faf929978a78bff723045621ab98f01d99b"
    )
