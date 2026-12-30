"""The secrets of a staff member's second factor are encrypted where they are
stored, and one that no key opens signs nobody in.

The sign-in's own steps are in ``test_staff_mfa.py``, a customer's rows in
``tests/integration/user/test_authenticator_secrets.py``.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import SESSION_KEY
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from rest_framework.test import APIClient
lazy from django.test.client import _MonkeyPatchedWSGIResponse

from admin import staff_mfa
from core.db.encrypted_fields import decrypt_value
from tenant.models import PlatformStaffToken
from tests.utils.authenticators import (
    APP,
    CODES,
    add_passkey,
    raw_rows,
    row_of,
    under_another_key,
    unencrypted,
)
from tests.utils.staff_mfa_page import (
    PASSWORD,
    Person,
    connect_app,
    page_url,
    post_step,
    prove,
)
from tests.utils.totp import frozen_totp_clock, totp_code

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

UNAVAILABLE = "Sign-in is temporarily unavailable, try again shortly."
TOKEN_LOGIN = "/api/v1/platform/auth/login"


@pytest.fixture(autouse=True)
def _as_in_production(settings):
    settings.SESSION_ENGINE = "core.session_store"
    settings.PUBLIC_SCHEMA_URLCONF = settings.ROOT_URLCONF
    cache.clear()
    with frozen_totp_clock():
        yield


@pytest.fixture
def person() -> Person:
    return Person()


def _sign_in(person, code) -> tuple[Client, _MonkeyPatchedWSGIResponse]:
    client = Client()
    client.post(
        reverse("admin:login"),
        {
            "step": "password",
            "username": person.user.email,
            "password": PASSWORD,
        },
    )
    answer = client.post(
        reverse("admin:login"), {"step": "code", "otp_code": code}
    )
    return client, answer


def _good_code(person, kind) -> str:
    return totp_code(person.secret) if kind == APP else person.codes[0]


def test_what_a_change_stores_is_encrypted(person):
    passkey = add_passkey(person.user)
    client = person.browser()
    secret, codes = connect_app(client, person.codes[0])
    post_step(client, "recovery")
    prove(client, totp_code(secret, 0), action="codes")

    app, seed = row_of(person.user, APP), row_of(person.user, CODES)
    raw = raw_rows(person.user)
    assert decrypt_value(app.data["secret"]) == secret
    assert app.data.keys() == {"secret"}
    assert seed.data.keys() == {"seed", "used_mask"}
    assert secret not in raw
    assert decrypt_value(seed.data["seed"]) not in raw
    assert not [code for code in codes if code in raw]
    assert row_of(person.user, "webauthn").data == passkey


def test_a_spent_code_leaves_the_seed_encrypted(person):
    stored = row_of(person.user, CODES).data

    client, answer = _sign_in(person, person.codes[3])

    assert answer.status_code == 302
    assert SESSION_KEY in client.session
    assert row_of(person.user, CODES).data == stored | {"used_mask": 1 << 3}


@pytest.mark.parametrize("kind", [APP, CODES])
def test_what_is_stored_signs_in(person, kind):
    client, answer = _sign_in(person, _good_code(person, kind))

    assert answer.status_code == 302
    assert SESSION_KEY in client.session


@pytest.mark.parametrize("stored", ["", None, 5, ["a"]])
def test_what_is_no_token_accepts_no_code(person, stored):
    app = row_of(person.user, APP)
    app.data = {"secret": stored}
    app.save()

    client, answer = _sign_in(person, totp_code(""))

    assert [str(e) for e in answer.context["form"].non_field_errors()] == [
        UNAVAILABLE
    ]
    assert SESSION_KEY not in client.session


class TestNoKeyOpensTheOther:
    """The app and the recovery codes are two rows, each its own factor."""

    @pytest.mark.parametrize(
        ("lost", "good"), [(APP, CODES), (CODES, APP)], ids=["app", "codes"]
    )
    def test_a_right_code_for_the_one_that_opens_signs_in(
        self, person, lost, good
    ):
        under_another_key(person.user, lost)

        client, answer = _sign_in(person, _good_code(person, good))

        assert answer.status_code == 302
        assert SESSION_KEY in client.session
        assert cache.get(staff_mfa._failures_key(person.user)) is None

    @pytest.mark.parametrize("lost", [APP, CODES])
    def test_any_other_code_is_refused_and_counted(self, person, lost):
        under_another_key(person.user, lost)

        for tried in range(1, staff_mfa.MAX_FAILURES + 1):
            client, answer = _sign_in(person, "000000")

            assert [
                str(error)
                for error in answer.context["form"].non_field_errors()
            ] == [UNAVAILABLE]
            assert SESSION_KEY not in client.session
            assert cache.get(staff_mfa._failures_key(person.user)) == tried

        good = _good_code(person, CODES if lost == APP else APP)
        client, answer = _sign_in(person, good)
        assert SESSION_KEY not in client.session
        assert answer.context["form"].has_error("__all__", "mfa_locked")


class TestNoKeyOpensIt:
    @pytest.fixture(
        autouse=True,
        params=[under_another_key, unencrypted],
        ids=["another key", "not encrypted"],
    )
    def _unreadable(self, person, request):
        request.param(person.user, APP, CODES)

    @pytest.mark.parametrize("kind", [APP, CODES])
    def test_the_sign_in_is_refused_and_says_so(self, person, kind):
        client, answer = _sign_in(person, _good_code(person, kind))

        assert answer.status_code == 200
        assert answer.context["form"].errors.as_data().keys() == {"__all__"}
        assert [str(e) for e in answer.context["form"].non_field_errors()] == [
            UNAVAILABLE
        ]
        assert SESSION_KEY not in client.session

    @pytest.mark.urls("tenant.urls_public")
    @pytest.mark.parametrize("kind", [APP, CODES])
    def test_the_token_endpoint_answers_503(self, person, kind):
        answer = APIClient().post(
            TOKEN_LOGIN,
            {
                "email": person.user.email,
                "password": PASSWORD,
                "code": _good_code(person, kind),
            },
        )

        assert answer.status_code == 503
        assert answer.json()["code"] == "staff_login_unavailable"
        assert not PlatformStaffToken.objects.exists()

    def test_the_persons_own_page_answers_503(self, person):
        answer = person.browser().get(page_url())

        assert answer.status_code == 503
        assert "temporarily_unavailable" in answer.content.decode()

    def test_the_log_names_the_row_and_no_value(self, person, caplog):
        rows = [row_of(person.user, kind).pk for kind in (APP, CODES)]
        stored = [
            row_of(person.user, APP).data["secret"],
            row_of(person.user, CODES).data["seed"],
        ]

        _sign_in(person, person.codes[0])

        lines = [r for r in caplog.records if r.name == "core.adapter"]
        assert {(r.levelname, r.exc_info) for r in lines} == {("ERROR", None)}
        assert sorted(r.getMessage() for r in lines) == [
            f"Authenticator {pk} of schema public cannot be decrypted with "
            "any key in FIELD_ENCRYPTION_KEYS: its owner cannot use it to "
            "sign in"
            for pk in rows
        ]
        assert not [value for value in stored if value in caplog.text]

    def test_the_attempt_stays_counted(self, person):
        """Given back, it would leave guessing at the other row unlimited."""
        _sign_in(person, "000000")

        assert cache.get(staff_mfa._failures_key(person.user)) == 1
