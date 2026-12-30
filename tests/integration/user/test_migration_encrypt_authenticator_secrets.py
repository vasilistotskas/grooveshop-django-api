"""``user.0048`` encrypts the authenticator secrets stored before it, while the
release before still serves: a code spent at that moment stays spent."""

from __future__ import annotations

import threading
from importlib import import_module

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor

from core.authenticator_secrets import (
    Rewrite,
    encrypted,
    is_encrypted,
    rewrite,
)
from core.db.encrypted_fields import decrypt_value, encrypt_value
from tests.utils.authenticators import (
    APP,
    CODES,
    add_passkey,
    in_the_form_before,
    raw_rows,
    row_of,
    under_another_key,
)
from tests.utils.concurrency import START_TIMEOUT_SECONDS, in_thread
from user.factories.account import UserAccountFactory

NAME = "0048_encrypt_authenticator_secrets"
migration = import_module(f"user.migrations.{NAME}")


def _migrate() -> None:
    """The migration's own function, on the models it gets."""
    state = MigrationExecutor(connection).loader.project_state(("user", NAME))
    with connection.schema_editor(atomic=False) as editor:
        migration.encrypt_authenticator_secrets(state.apps, editor)


def _person():
    person = UserAccountFactory(num_addresses=0)
    TOTP.activate(person, generate_totp_secret())
    RecoveryCodes.activate(person)
    return person


@pytest.mark.django_db
def test_rows_of_both_forms_twice():
    before, now = _person(), _person()
    passkey = add_passkey(before)
    codes = RecoveryCodes(row_of(before, CODES))
    spent, unspent = codes.generate_codes()[:2]
    assert codes.validate_code(spent)
    plain = in_the_form_before(before)
    kept = {
        name: value
        for name, value in row_of(before, CODES).data.items()
        if name != "seed"
    }
    stored_now = raw_rows(now)

    _migrate()

    assert kept["used_mask"] == 1
    app, seed = row_of(before, APP).data, row_of(before, CODES).data
    assert app.keys() == {"secret"}
    assert decrypt_value(app["secret"]) == plain["secret"]
    assert decrypt_value(seed["seed"]) == plain["seed"]
    assert seed == kept | {"seed": seed["seed"]}
    assert row_of(before, "webauthn").data == passkey
    assert raw_rows(now) == stored_now
    codes = RecoveryCodes(row_of(before, CODES))
    assert not codes.validate_code(spent)
    assert codes.validate_code(unspent)

    after_first = raw_rows(before)
    _migrate()
    assert raw_rows(before) == after_first


@pytest.mark.django_db
def test_codes_that_came_from_another_system():
    person = UserAccountFactory(num_addresses=0)
    row = Authenticator.objects.create(
        user=person,
        type=CODES,
        data={"migrated_codes": ["11112222", encrypt_value("33334444")]},
    )

    _migrate()

    stored = row_of(person, CODES).data
    assert stored.keys() == {"migrated_codes"}
    assert all(is_encrypted(code) for code in stored["migrated_codes"])
    row.refresh_from_db()
    assert row.wrap().get_unused_codes() == ["11112222", "33334444"]


@pytest.mark.django_db
def test_a_row_under_a_key_that_is_gone_does_not_stop_it():
    """It is encrypted, which is all this asks; ``rotate_tenant_secrets`` is
    what names it."""
    lost, before = _person(), _person()
    under_another_key(lost, APP, CODES)
    stored = raw_rows(lost)
    in_the_form_before(before)

    _migrate()

    assert raw_rows(lost) == stored
    assert is_encrypted(row_of(before, APP).data["secret"])


@pytest.mark.django_db
def test_a_row_removed_since_it_was_listed_is_passed_over():
    person = _person()
    pk = row_of(person, APP).pk
    Authenticator.objects.filter(pk=pk).delete()

    assert rewrite(Authenticator, pk, encrypted) is Rewrite.GONE


@pytest.mark.django_db(transaction=True)
class TestACodeSpentMeanwhile:
    @pytest.fixture
    def person(self):
        person = _person()
        in_the_form_before(person)
        return person

    def _assert_spent_and_encrypted(self, person, code) -> None:
        stored = row_of(person, CODES).data
        assert stored["used_mask"] == 1
        assert is_encrypted(stored["seed"])
        assert not RecoveryCodes(row_of(person, CODES)).validate_code(code)

    def test_the_conversion_waits_for_a_sign_in(self, person):
        """The sign-in has marked the code and not committed: converting what
        was there before it would make the code good again."""
        row = row_of(person, CODES)
        code = RecoveryCodes(row).generate_codes()[0]
        failures: list[BaseException] = []

        with transaction.atomic():
            assert RecoveryCodes(row).validate_code(code)
            conversion = in_thread(_migrate, failures)
            waited = conversion.blocked_within(START_TIMEOUT_SECONDS)
        conversion.finish(START_TIMEOUT_SECONDS)

        assert failures == []
        assert waited
        self._assert_spent_and_encrypted(person, code)

    def test_a_sign_in_waits_for_the_conversion(self, person):
        """The conversion has read the row and not written it."""
        row = row_of(person, CODES)
        code = RecoveryCodes(row).generate_codes()[0]
        read, go_on = threading.Event(), threading.Event()
        failures: list[BaseException] = []
        accepted: list[bool] = []

        def paused(value: str) -> str:
            read.set()
            assert go_on.wait(START_TIMEOUT_SECONDS)
            return encrypted(value)

        conversion = in_thread(
            lambda: rewrite(Authenticator, row.pk, paused), failures
        )
        assert read.wait(START_TIMEOUT_SECONDS), failures
        sign_in = in_thread(
            lambda: accepted.append(RecoveryCodes(row).validate_code(code)),
            failures,
        )
        waited = sign_in.blocked_within(START_TIMEOUT_SECONDS)
        go_on.set()
        conversion.finish(START_TIMEOUT_SECONDS)
        sign_in.finish(START_TIMEOUT_SECONDS)

        assert failures == []
        assert waited
        assert accepted == [True]
        self._assert_spent_and_encrypted(person, code)
