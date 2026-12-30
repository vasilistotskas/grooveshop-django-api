"""``user.0048`` stores the authenticator secrets of every row encrypted, and
changes nothing else of a row: a code that is spent stays spent."""

from __future__ import annotations

from importlib import import_module

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor

from core.db.encrypted_fields import decrypt_value, encrypt_value
from tests.utils.authenticators import (
    APP,
    CODES,
    add_passkey,
    raw_rows,
    row_of,
    under_another_key,
    unencrypted,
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
def test_every_row_is_encrypted_once():
    person, untouched = _person(), _person()
    passkey = add_passkey(person)
    codes = row_of(person, CODES).wrap()
    spent, unspent = codes.generate_codes()[:2]
    assert codes.validate_code(spent)
    plain = unencrypted(person, APP, CODES)
    stored = raw_rows(untouched)

    _migrate()

    app, seed = row_of(person, APP).data, row_of(person, CODES).data
    assert app.keys() == {"secret"}
    assert decrypt_value(app["secret"]) == plain["secret"]
    assert decrypt_value(seed["seed"]) == plain["seed"]
    assert seed == {"seed": seed["seed"], "used_mask": 1}
    assert row_of(person, "webauthn").data == passkey
    assert raw_rows(untouched) == stored
    codes = row_of(person, CODES).wrap()
    assert not codes.validate_code(spent)
    assert codes.validate_code(unspent)

    after_first = raw_rows(person)
    _migrate()
    assert raw_rows(person) == after_first


@pytest.mark.django_db
def test_codes_that_came_from_another_system():
    person = UserAccountFactory(num_addresses=0)
    Authenticator.objects.create(
        user=person,
        type=CODES,
        data={"migrated_codes": ["11112222", encrypt_value("33334444")]},
    )

    _migrate()

    row = row_of(person, CODES)
    assert row.data.keys() == {"migrated_codes"}
    assert "11112222" not in raw_rows(person)
    assert row.wrap().get_unused_codes() == ["11112222", "33334444"]


@pytest.mark.django_db
def test_a_row_under_a_key_that_is_gone_does_not_stop_it():
    lost, person = _person(), _person()
    under_another_key(lost, APP, CODES)
    stored = raw_rows(lost)
    plain = unencrypted(person, APP)

    _migrate()

    assert raw_rows(lost) == stored
    assert decrypt_value(row_of(person, APP).data["secret"]) == plain["secret"]


@pytest.mark.django_db(transaction=True)
def test_it_waits_for_a_code_being_spent():
    person = _person()
    unencrypted(person, CODES)
    failures: list[BaseException] = []

    with transaction.atomic():
        row = Authenticator.objects.select_for_update().get(
            user=person, type=CODES
        )
        row.data["used_mask"] = 1
        row.save()
        conversion = in_thread(_migrate, failures)
        waited = conversion.blocked_within(START_TIMEOUT_SECONDS)
    conversion.finish(START_TIMEOUT_SECONDS)

    assert failures == []
    assert waited
    codes = row_of(person, CODES)
    assert codes.data["used_mask"] == 1
    assert len(codes.wrap().get_unused_codes()) == 9
