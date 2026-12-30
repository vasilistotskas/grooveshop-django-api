"""The secrets of a customer's second factor are encrypted where they are
stored, through allauth's own endpoints, and one that no key opens signs
nobody in.

Staff are in ``tests/integration/admin/test_staff_authenticator_secrets.py``,
the two schemas in ``tests_mt/test_authenticator_secrets_per_schema.py``.
"""

from __future__ import annotations

import json

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.core.cache import cache
from django.test import Client
lazy from django.test.client import _MonkeyPatchedWSGIResponse

from core.db.encrypted_fields import decrypt_value
from tests.utils.authenticators import (
    APP,
    CODES,
    in_the_form_before,
    raw_rows,
    row_of,
    under_another_key,
)
from tests.utils.totp import frozen_totp_clock, totp_code
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

BASE = "/_allauth/app/v1"
PASSWORD = "S3cure-pass-phrase!"


@pytest.fixture(autouse=True)
def _fresh_state():
    cache.clear()
    with frozen_totp_clock():
        yield


@pytest.fixture
def customer():
    account = UserAccountFactory(plain_password=PASSWORD)
    EmailAddress.objects.create(
        user=account, email=account.email, verified=True, primary=True
    )
    return account


def _call(method: str, path: str, body=None, token=None):
    headers = {"HTTP_X_SESSION_TOKEN": token} if token else {}
    return getattr(Client(), method)(
        f"{BASE}{path}",
        data=json.dumps(body) if body is not None else None,
        content_type="application/json",
        **headers,
    )


def _password(customer) -> str:
    """The session of a customer who gave their password."""
    return _call(
        "post", "/auth/login", {"email": customer.email, "password": PASSWORD}
    ).json()["meta"]["session_token"]


def _confirm_the_password(token: str) -> None:
    """What allauth asks before a change of the second factor, and before it
    shows recovery codes."""
    answer = _call(
        "post", "/auth/reauthenticate", {"password": PASSWORD}, token=token
    )
    assert answer.status_code == 200


def _enrol(customer) -> tuple[str, list[str]]:
    secret = generate_totp_secret()
    TOTP.activate(customer, secret)
    return secret, RecoveryCodes.activate(customer).generate_codes()


def _authenticate(
    customer, code: str
) -> tuple[_MonkeyPatchedWSGIResponse, str]:
    """The answer to *code* after the password, and the session asked with."""
    token = _password(customer)
    answer = _call(
        "post", "/auth/2fa/authenticate", {"code": code}, token=token
    )
    return answer, token


def test_what_connecting_an_app_stores_is_encrypted(customer):
    token = _password(customer)
    secret = _call("get", "/account/authenticators/totp", token=token).json()[
        "meta"
    ]["secret"]
    _confirm_the_password(token)

    connected = _call(
        "post",
        "/account/authenticators/totp",
        {"code": totp_code(secret)},
        token=token,
    )
    codes = _call(
        "get", "/account/authenticators/recovery-codes", token=token
    ).json()["data"]["unused_codes"]

    app, seed = row_of(customer, APP), row_of(customer, CODES)
    raw = raw_rows(customer)
    assert connected.status_code == 200
    assert decrypt_value(app.data["secret"]) == secret
    assert app.data.keys() == {"secret"}
    # ``viewed_at``: allauth notes that the codes were shown.
    assert seed.data.keys() == {"seed", "used_mask", "viewed_at"}
    assert seed.wrap().get_unused_codes() == codes
    assert secret not in raw
    assert decrypt_value(seed.data["seed"]) not in raw


@pytest.mark.parametrize("kind", [APP, CODES])
@pytest.mark.parametrize("before", [False, True], ids=["encrypted", "before"])
def test_either_stored_form_signs_in(customer, kind, before):
    secret, codes = _enrol(customer)
    if before:
        plain = in_the_form_before(customer)
        assert all(value in raw_rows(customer) for value in plain.values())

    answer, _token = _authenticate(
        customer, totp_code(secret) if kind == APP else codes[0]
    )

    assert answer.status_code == 200
    assert answer.json()["meta"]["is_authenticated"] is True


class TestNoKeyOpensIt:
    @pytest.mark.parametrize("kind", [APP, CODES])
    def test_the_sign_in_is_refused_and_says_so(self, customer, kind):
        secret, codes = _enrol(customer)
        under_another_key(customer, APP, CODES)

        answer, token = _authenticate(
            customer, totp_code(secret) if kind == APP else codes[0]
        )

        assert answer.status_code == 503
        body = answer.json()
        assert body["status"] == 503
        assert [error["code"] for error in body["errors"]] == [
            "temporarily_unavailable"
        ]
        session = _call("get", "/auth/session", token=token)
        assert session.status_code == 401
        assert session.json()["meta"]["is_authenticated"] is False

    def test_the_accounts_pages_answer_the_same(self, customer, caplog):
        token = _password(customer)
        _enrol(customer)
        _confirm_the_password(token)
        under_another_key(customer, CODES)

        answers = [
            _call("get", path, token=token)
            for path in (
                "/account/authenticators",
                "/account/authenticators/recovery-codes",
            )
        ]

        assert [answer.status_code for answer in answers] == [503, 503]
        lines = [
            r.getMessage() for r in caplog.records if r.name == "core.adapter"
        ]
        pk = row_of(customer, CODES).pk
        assert len(lines) == 2
        assert all(
            line.startswith(f"Authenticator {pk} of schema public ")
            for line in lines
        )
