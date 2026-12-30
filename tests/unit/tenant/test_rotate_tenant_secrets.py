"""``rotate_tenant_secrets``: move every stored secret to the primary key.

The schemas are ``tests_mt/test_authenticator_secrets_per_schema.py``'s."""

from __future__ import annotations

import threading
from io import StringIO

import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction

from core import authenticator_secrets
from core.authenticator_secrets import Rotation, rotate
from core.db.encrypted_fields import decrypt_value, encrypt_value, rotate_value
from tenant.models import Tenant
from tests.utils.authenticators import (
    APP,
    CODES,
    raw_rows,
    row_of,
    under_another_key,
    unencrypted,
)
from tests.utils.concurrency import START_TIMEOUT_SECONDS, in_thread
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def _raw(tenant: Tenant, column: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {column} FROM tenant_tenant WHERE id = %s",
            [tenant.pk],
        )
        return cursor.fetchone()[0]


@pytest.fixture
def rotated_setup(settings):
    # Isolate the credentials counted here from migrated stores, whose
    # VAPID keys were encrypted before this test supplied its key ring.
    Tenant.objects.update(vapid_private_key="", vapid_public_key="")
    old = Fernet.generate_key().decode()
    new = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEYS = [old]
    tenant = store_tenant(
        "rotate_one",
        stripe_secret_key="sk_live_rotate",
        acp_bearer_token="chat-rotate",
    )
    settings.FIELD_ENCRYPTION_KEYS = [new, old]
    return tenant, old, new


def _run() -> str:
    out = StringIO()
    call_command("rotate_tenant_secrets", stdout=out)
    return out.getvalue()


def test_secrets_end_up_readable_with_only_the_new_key(settings, rotated_setup):
    tenant, _old, new = rotated_setup
    output = _run()
    assert "Re-encrypted 3 value(s) across 1 tenant(s)" in output

    settings.FIELD_ENCRYPTION_KEYS = [new]
    loaded = Tenant.objects.get(pk=tenant.pk)
    assert loaded.stripe_secret_key == "sk_live_rotate"
    assert loaded.acp_bearer_token == "chat-rotate"
    assert loaded.vapid_private_key == tenant.vapid_private_key


def test_a_second_run_writes_nothing(rotated_setup):
    tenant, _old, _new = rotated_setup
    _run()
    after_first = _raw(tenant, "stripe_secret_key_encrypted")
    output = _run()
    assert "Re-encrypted 0 value(s) across 0 tenant(s)" in output
    assert _raw(tenant, "stripe_secret_key_encrypted") == after_first


def test_only_counts_are_printed(rotated_setup):
    output = _run()
    assert "sk_live_rotate" not in output
    assert "chat-rotate" not in output


def test_a_token_no_key_opens_aborts_without_writing(settings, rotated_setup):
    tenant, _old, _new = rotated_setup
    before = _raw(tenant, "stripe_secret_key_encrypted")
    settings.FIELD_ENCRYPTION_KEYS = [Fernet.generate_key().decode()]
    with pytest.raises(CommandError, match="stripe_secret_key"):
        _run()
    assert _raw(tenant, "stripe_secret_key_encrypted") == before


class TestAuthenticators:
    def _person(self):
        person = UserAccountFactory(num_addresses=0)
        secret = generate_totp_secret()
        TOTP.activate(person, secret)
        codes = RecoveryCodes.activate(person)
        assert codes.validate_code(codes.generate_codes()[0])
        return person, secret, codes.generate_codes()

    def test_the_rows_end_up_readable_with_only_the_new_key(self, settings):
        (new,) = settings.FIELD_ENCRYPTION_KEYS
        older, current = self._person(), self._person()
        old = under_another_key(older[0], APP, CODES)
        untouched = raw_rows(current[0])
        settings.FIELD_ENCRYPTION_KEYS = [new, old]

        output = _run()

        assert (
            "Authenticators in 1 schema(s): re-encrypted 2; 2 already under "
            "the primary key.\n"
        ) in output
        settings.FIELD_ENCRYPTION_KEYS = [new]
        for person, secret, codes in (older, current):
            assert decrypt_value(row_of(person, APP).data["secret"]) == secret
            assert row_of(person, CODES).data["used_mask"] == 1
            assert row_of(person, CODES).wrap().get_unused_codes() == codes[1:]
            assert secret not in output
        assert raw_rows(current[0]) == untouched

        after_first = raw_rows(older[0])
        assert "re-encrypted 0; 4 already" in _run()
        assert raw_rows(older[0]) == after_first

    def test_codes_that_came_from_another_system(self, settings):
        """The older token is written here: ``under_another_key`` finds the
        secrets of a row the way the command does."""
        (new,) = settings.FIELD_ENCRYPTION_KEYS
        old = Fernet.generate_key().decode()
        person = UserAccountFactory(num_addresses=0)
        settings.FIELD_ENCRYPTION_KEYS = [old]
        Authenticator.objects.create(
            user=person,
            type=CODES,
            data={"migrated_codes": [encrypt_value("11112222")]},
        )
        settings.FIELD_ENCRYPTION_KEYS = [new, old]

        _run()

        settings.FIELD_ENCRYPTION_KEYS = [new]
        assert row_of(person, CODES).wrap().get_unused_codes() == ["11112222"]

    @pytest.mark.parametrize(
        "unreadable",
        [under_another_key, unencrypted],
        ids=["another key", "not encrypted"],
    )
    def test_one_no_key_opens_stops_it_before_anything_is_written(
        self, settings, rotated_setup, unreadable
    ):
        """What can be read, the tenant's own secrets among it, stays as it
        is."""
        tenant, _old, _new = rotated_setup
        (older, *_), (lost, *_) = self._person(), self._person()
        settings.FIELD_ENCRYPTION_KEYS = [
            *settings.FIELD_ENCRYPTION_KEYS,
            under_another_key(older, APP, CODES),
        ]
        unreadable(lost, CODES)
        stored = raw_rows(older), raw_rows(lost)
        tenant_token = _raw(tenant, "stripe_secret_key_encrypted")
        seed = row_of(lost, CODES)

        with pytest.raises(CommandError) as refused:
            _run()

        assert str(refused.value).startswith(
            f"Schema public, authenticator {seed.pk}: "
        )
        assert seed.data["seed"] not in str(refused.value)
        assert (raw_rows(older), raw_rows(lost)) == stored
        assert _raw(tenant, "stripe_secret_key_encrypted") == tenant_token

    @pytest.mark.parametrize("stored", ["", None, 5])
    def test_what_is_no_token_stops_it_too(self, rotated_setup, stored):
        person, *_ = self._person()
        app = row_of(person, APP)
        app.data = {"secret": stored}
        app.save()

        with pytest.raises(CommandError) as refused:
            _run()

        assert str(refused.value).startswith(
            f"Schema public, authenticator {app.pk}: "
        )
        assert row_of(person, APP).data == {"secret": stored}

    def test_a_row_removed_since_it_was_listed_is_passed_over(self):
        person, *_ = self._person()
        pk = row_of(person, APP).pk
        Authenticator.objects.filter(pk=pk).delete()

        assert rotate(pk) is Rotation.GONE


@pytest.mark.django_db(transaction=True)
class TestACodeSpentMeanwhile:
    """A sign-in and the rotation of the same row wait for each other, so the
    code is spent and the row under the new key, whichever comes first."""

    @pytest.fixture
    def codes(self, settings) -> Authenticator:
        person = UserAccountFactory(num_addresses=0)
        RecoveryCodes.activate(person)
        old = under_another_key(person, CODES)
        settings.FIELD_ENCRYPTION_KEYS = [*settings.FIELD_ENCRYPTION_KEYS, old]
        return row_of(person, CODES)

    def _assert_spent_and_rotated(self, settings, row, code) -> None:
        settings.FIELD_ENCRYPTION_KEYS = settings.FIELD_ENCRYPTION_KEYS[:1]
        row.refresh_from_db()
        assert row.data["used_mask"] == 1
        assert not RecoveryCodes(row).validate_code(code)

    def test_the_rotation_waits_for_a_sign_in(self, settings, codes):
        """The sign-in has marked the code and not committed."""
        code = codes.wrap().generate_codes()[0]
        failures: list[BaseException] = []

        with transaction.atomic():
            assert codes.wrap().validate_code(code)
            rotation = in_thread(lambda: rotate(codes.pk), failures)
            waited = rotation.blocked_within(START_TIMEOUT_SECONDS)
        rotation.finish(START_TIMEOUT_SECONDS)

        assert failures == []
        assert waited
        self._assert_spent_and_rotated(settings, codes, code)

    def test_a_sign_in_waits_for_the_rotation(
        self, settings, codes, monkeypatch
    ):
        """The rotation has read the row and not written it."""
        code = codes.wrap().generate_codes()[0]
        read, go_on = threading.Event(), threading.Event()
        failures: list[BaseException] = []
        accepted: list[bool] = []

        def paused(token: str) -> str:
            read.set()
            assert go_on.wait(START_TIMEOUT_SECONDS)
            return rotate_value(token)

        monkeypatch.setattr(authenticator_secrets, "rotate_value", paused)
        rotation = in_thread(lambda: rotate(codes.pk), failures)
        assert read.wait(START_TIMEOUT_SECONDS), failures
        sign_in = in_thread(
            lambda: accepted.append(codes.wrap().validate_code(code)), failures
        )
        waited = sign_in.blocked_within(START_TIMEOUT_SECONDS)
        go_on.set()
        rotation.finish(START_TIMEOUT_SECONDS)
        sign_in.finish(START_TIMEOUT_SECONDS)

        assert failures == []
        assert waited
        assert accepted == [True]
        self._assert_spent_and_rotated(settings, codes, code)
