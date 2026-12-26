"""A daily limit on code attempts, per address and purpose
(``user.code_attempts``): the count, and the sign-in code."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from inspect import getsource, unwrap
from io import StringIO

import pytest
from allauth.account import app_settings
from allauth.account.models import EmailAddress
from django.core import mail
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import Client
from django.urls import get_resolver, resolve, reverse
from django.utils import translation
from django_tenants.utils import schema_context
from rest_framework import status

from core import cache_backend
from settings import auth as auth_settings
from tests.integration.user.test_allauth_response_contract import (
    assert_documented,
    document,  # noqa: F401
)
from tests.utils.routes import routes
from user.code_attempts import CodeAttempts, SignUpMails
from user.counted_codes import CountedCodeMixin, CountedCodePageMixin
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"
CUSTOMER = "customer@example.com"
NOBODY = "nobody@example.com"
LIMIT = 4
USED_UP = {
    "status": 429,
    "errors": [
        {
            "code": "code_attempts_used_up",
            "message": "Too many wrong codes were entered for this address "
            "today. Sign in another way, or try again tomorrow.",
        }
    ],
}


@pytest.fixture(autouse=True)
def _limit(settings):
    settings.CODE_ATTEMPTS_PER_DAY = {
        "sign_in": LIMIT,
        "prove_address": LIMIT,
        "reauthenticate": LIMIT,
    }


@pytest.fixture
def customer() -> UserAccount:
    account = UserAccountFactory(
        email=CUSTOMER, num_addresses=0, plain_password=PASSWORD
    )
    EmailAddress.objects.create(
        user=account, email=CUSTOMER, verified=True, primary=True
    )
    return account


def _end_waits() -> None:
    """As if a while had passed for allauth's own limits; the day goes on."""
    cache.delete_raw_keys([k for k in cache.keys("*allauth:rl*") if k])


def _call(path, body=None, token=None, method="post"):
    _end_waits()
    headers = {"X-Language": "en"}
    if token:
        headers["X-Session-Token"] = token
    return getattr(Client(), method)(
        f"{BASE}{path}",
        data=json.dumps(body or {}),
        content_type="application/json",
        headers=headers,
    )


def _ask(email) -> str:
    mail.outbox.clear()
    response = _call("/auth/code/request", {"email": email})
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    return response.json()["meta"]["session_token"]


def _code() -> str:
    match = re.search(r"\b(\d{6})\b", mail.outbox[-1].body)
    assert match, mail.outbox[-1].body
    return match[1]


def _enter(token, code="wrong!"):
    return _call("/auth/code/confirm", {"code": code}, token)


def _use_up(email, times=LIMIT) -> None:
    for _ in range(times):
        attempts = CodeAttempts("sign_in", email)
        assert attempts.take()


def test_the_limit_of_a_day():
    assert auth_settings.CODE_ATTEMPTS_PER_DAY == {
        "sign_in": 20,
        "prove_address": 15,
        "reauthenticate": 20,
    }
    assert auth_settings.SIGN_UP_MAILS_PER_DAY == 10


@pytest.mark.parametrize("email", [CUSTOMER, NOBODY])
class TestTheSignInCode:
    """The same for an address with an account and one without."""

    def test_wrong_codes_are_counted_across_sign_ins(self, customer, email):
        first, second = _ask(email), _ask(email)
        answers = [
            _enter(token).status_code
            for token in (first, first, second, second)
        ]
        assert answers == [status.HTTP_400_BAD_REQUEST] * LIMIT

        response = _enter(second)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json() == USED_UP

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_whatever_the_method(self, customer, email, method):
        token = _ask(email)
        _use_up(email, LIMIT - 1)

        _call("/auth/code/confirm", {"code": "wrong!"}, token, method)

        assert _enter(token).json() == USED_UP

    def test_no_code_is_mailed_that_could_not_be_used(self, customer, email):
        token = _ask(email)
        _use_up(email)
        mail.outbox.clear()

        for response in (
            _call("/auth/code/request", {"email": email}),
            _call("/auth/code/resend", token=token),
        ):
            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            assert response.json()["errors"] == USED_UP["errors"]
        assert mail.outbox == []

    def test_one_mailbox_in_any_spelling(self, customer, email):
        _use_up(f" {email.upper()} ")

        assert (
            _call("/auth/code/request", {"email": email}).status_code
            == status.HTTP_429_TOO_MANY_REQUESTS
        )

    def test_on_the_page(self, customer, email):
        with translation.override("el"):
            in_greek = str(CodeAttempts("sign_in", email).text)
        browser = Client()
        page = reverse("account_confirm_login_code")
        browser.post(reverse("account_request_login_code"), {"email": email})
        for _ in range(2):
            browser.post(page, {"code": "wrong!"})
        _use_up(email, LIMIT - 2)
        mail.outbox.clear()

        for body in ({"code": "wrong!"}, {"action": "resend"}):
            response = browser.post(page, body)

            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
            html = response.content.decode()
            assert in_greek in html
            assert 'name="code"' in html
        assert mail.outbox == []
        _end_waits()
        asked = Client().post(
            reverse("account_request_login_code"), {"email": email}
        )
        assert in_greek in asked.content.decode()
        assert mail.outbox == []


class TestARightCode:
    def test_is_not_counted(self, customer):
        _use_up(CUSTOMER, LIMIT - 1)
        for _ in range(2):
            token = _ask(CUSTOMER)
            assert _enter(token, _code()).status_code == status.HTTP_200_OK

        assert not CodeAttempts("sign_in", CUSTOMER).used_up()
        assert _enter(_ask(CUSTOMER)).status_code == 400

    def test_nor_on_the_page(self, customer):
        _use_up(CUSTOMER, LIMIT - 1)
        for _ in range(2):
            _end_waits()
            browser = Client()
            mail.outbox.clear()
            browser.post(
                reverse("account_request_login_code"), {"email": CUSTOMER}
            )
            browser.post(
                reverse("account_confirm_login_code"), {"code": _code()}
            )
            assert browser.session["_auth_user_id"] == str(customer.pk)

    def test_past_the_limit_is_not_looked_at(self, customer):
        token = _ask(CUSTOMER)
        code = _code()
        _use_up(CUSTOMER)

        assert _enter(token, code).json() == USED_UP
        customer.refresh_from_db()
        assert customer.last_login is None

    def test_nor_on_the_page_past_the_limit(self, customer):
        browser = Client()
        mail.outbox.clear()
        browser.post(reverse("account_request_login_code"), {"email": CUSTOMER})
        code = _code()
        _use_up(CUSTOMER)
        page = reverse("account_confirm_login_code")
        browser.get(page)  # which says that the code was sent, once

        def shown(entered):
            html = browser.post(page, {"code": entered}).content.decode()
            return re.sub(r'middlewaretoken" value="\w+"', "", html)

        assert shown(code) == shown("wrong!")
        assert "_auth_user_id" not in browser.session


class TestAnEmptyEntry:
    """No attempt, for the day's count or for allauth's of the code."""

    @pytest.mark.parametrize("body", [{}, {"code": ""}, {"code": "  "}])
    def test_is_not_counted(self, customer, body):
        token = _ask(CUSTOMER)
        code = _code()

        for _ in range(LIMIT + 1):
            response = _call("/auth/code/confirm", body, token)
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert [e["code"] for e in response.json()["errors"]] == [
                "required"
            ]

        assert cache.keys("*daily_limit*") == []
        assert _enter(token, code).status_code == status.HTTP_200_OK

    def test_nor_on_the_page(self, customer):
        browser = Client()
        mail.outbox.clear()
        browser.post(reverse("account_request_login_code"), {"email": CUSTOMER})
        code = _code()
        page = reverse("account_confirm_login_code")

        for _ in range(LIMIT + 1):
            response = browser.post(page, {"code": " "})
            assert response.status_code == status.HTTP_200_OK
            assert response.context["form"].has_error("code", "required")

        assert cache.keys("*daily_limit*") == []
        browser.post(page, {"code": code})
        assert browser.session["_auth_user_id"] == str(customer.pk)

    def test_past_the_limit_is_answered_like_any_other(self, customer):
        token = _ask(CUSTOMER)
        _use_up(CUSTOMER)

        assert _enter(token, "").json() == USED_UP


class TestTheCustomerMeanwhile:
    def test_signs_in_another_way(self, customer):
        _use_up(CUSTOMER)

        assert (
            _call(
                "/auth/login", {"email": CUSTOMER, "password": PASSWORD}
            ).status_code
            == status.HTTP_200_OK
        )
        mail.outbox.clear()
        _call("/auth/password/request", {"email": CUSTOMER})
        assert [message.to for message in mail.outbox] == [[CUSTOMER]]

    def test_another_address_is_not_concerned(self, customer):
        _use_up(NOBODY)

        assert _enter(_ask(CUSTOMER), _code()).status_code == 200


class TestTheCount:
    def test_each_purpose_has_its_own(self):
        _use_up(CUSTOMER)

        assert [
            CodeAttempts(purpose, CUSTOMER).used_up()
            for purpose in ("sign_in", "prove_address", "reauthenticate")
        ] == [True, False, False]

    def test_each_store_has_its_own(self):
        _use_up(CUSTOMER)

        with schema_context("another_store"):
            assert not CodeAttempts("sign_in", CUSTOMER).used_up()

    def test_lasts_a_day_from_the_first(self):
        _use_up(CUSTOMER)
        [key] = cache.keys("*daily_limit*")
        redis = cache._cache.get_client()
        assert 86_390 < redis.ttl(key) <= 86_400
        redis.expire(key, 100)

        assert not CodeAttempts("sign_in", CUSTOMER).take()

        assert redis.ttl(key) <= 100
        assert CUSTOMER not in key

    def test_requests_at_once_do_not_pass_it_together(self):
        attempts = CodeAttempts("sign_in", CUSTOMER)
        with ThreadPoolExecutor(8) as pool:
            taken = list(pool.map(lambda _: attempts.take(), range(40)))

        assert taken.count(True) == LIMIT

    def test_says_so_once_in_the_log(self, caplog):
        with caplog.at_level(logging.WARNING, logger="user.code_attempts"):
            for _ in range(LIMIT + 3):
                CodeAttempts("sign_in", CUSTOMER).take()

        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert record.limit == "code_attempts:sign_in"
        assert CUSTOMER not in json.dumps(vars(record), default=str)

    def test_a_right_code_at_the_limit_does_not_log_the_warning_twice(
        self, caplog
    ):
        _use_up(CUSTOMER, LIMIT - 1)
        right = CodeAttempts("sign_in", CUSTOMER)
        assert right.take()
        with caplog.at_level(logging.WARNING, logger="user.code_attempts"):
            assert not CodeAttempts("sign_in", CUSTOMER).take()
            right.give_back()
            assert not CodeAttempts("sign_in", CUSTOMER).take()

        assert len(caplog.records) == 1

    def test_a_try_given_back_after_the_day_ends_leaves_the_next_day_alone(
        self,
    ):
        first_day = CodeAttempts("sign_in", CUSTOMER)
        assert first_day.take()
        cache.delete_raw_keys(cache.keys("*daily_limit*"))
        _use_up(CUSTOMER, LIMIT)

        first_day.give_back()

        assert CodeAttempts("sign_in", CUSTOMER).used_up()

    def test_that_cannot_be_kept_refuses(self, customer, monkeypatch):
        token = _ask(CUSTOMER)
        code = _code()

        def away(*args, **kwargs):
            raise cache_backend.REDIS_UNAVAILABLE[0]("away")

        monkeypatch.setattr(cache_backend.CustomCache, "take_in_window", away)

        assert (
            _enter(token, code).status_code
            == status.HTTP_503_SERVICE_UNAVAILABLE
        )


def test_the_answer_is_documented(document, customer):  # noqa: F811
    token = _ask(CUSTOMER)
    _use_up(CUSTOMER)

    for path, response in (
        ("/auth/code/confirm", _enter(token)),
        (
            "/auth/code/request",
            _call("/auth/code/request", {"email": CUSTOMER}),
        ),
        ("/auth/code/resend", _call("/auth/code/resend", token=token)),
    ):
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert_documented(document, path, "post", response)


def _judges_a_code(callback) -> bool:
    """Whether the view, by allauth's own source, counts a wrong code against
    a process that has one."""
    view = unwrap(callback)
    view_class = getattr(view, "view_class", None)
    return any(
        ".record_invalid_attempt(" in getsource(source)
        for source in (view_class.__mro__ if view_class else (view,))
        if source.__module__.startswith("allauth.")
    )


def test_every_route_that_takes_a_code_counts_it():
    """The routes are found by what allauth's views call, so one that an
    upgrade adds or moves is here too. A password is reset by a link, and no
    store sends a code to a phone."""
    counted = {
        route: issubclass(
            unwrap(resolve(f"/{route}").func).view_class,
            (CountedCodeMixin, CountedCodePageMixin),
        )
        for route, callback in routes(get_resolver().url_patterns)
        if _judges_a_code(callback)
    }

    assert counted == {
        "_allauth/app/v1/auth/code/confirm": True,
        "_allauth/app/v1/auth/email/verify": True,
        "_allauth/app/v1/auth/reauthenticate/code/confirm": True,
        "accounts/login/code/confirm/": True,
        "accounts/confirm-email/": True,
        "accounts/reauthenticate/code/confirm/": True,
        "_allauth/app/v1/auth/password/reset": False,
        "_allauth/app/v1/auth/phone/verify": False,
    }
    assert not app_settings.PASSWORD_RESET_BY_CODE_ENABLED


class TestTheCommandThatLiftsThem:
    def _run(self, email=CUSTOMER, **options) -> str:
        out = StringIO()
        call_command("clear_address_limits", email, stdout=out, **options)
        return out.getvalue()

    def test_lifts_every_limit_of_the_address_in_the_store(self):
        def counts(email):
            return [
                *(
                    CodeAttempts(purpose, email)
                    for purpose in (
                        "sign_in",
                        "prove_address",
                        "reauthenticate",
                    )
                ),
                SignUpMails(email),
            ]

        _use_up(CUSTOMER)
        with schema_context("webside"):
            for limit in (*counts(CUSTOMER), *counts(NOBODY)):
                limit.take()
            assert len(cache.keys("*daily_limit*")) == 8

        out = self._run(f" {CUSTOMER.upper()} ", tenant="webside")

        assert (
            "Cleared: sign_in, prove_address, reauthenticate, sign_up_mails"
            in out
        )
        with schema_context("webside"):
            assert len(cache.keys("*daily_limit*")) == 4
            assert not any(limit.clear() for limit in counts(CUSTOMER))
        assert CodeAttempts("sign_in", CUSTOMER).used_up()

    def test_says_when_there_was_none(self):
        assert "Nothing was counted" in self._run(tenant="webside")

    def test_asks_which_store(self):
        with pytest.raises(CommandError, match="--tenant"):
            self._run()
