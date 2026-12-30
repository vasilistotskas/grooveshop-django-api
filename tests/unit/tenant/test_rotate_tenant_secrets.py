"""``rotate_tenant_secrets``: move every stored secret to the primary key.

The schemas are ``tests_mt/test_authenticator_secrets_per_schema.py``'s."""

from __future__ import annotations

from io import StringIO

import pytest
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection

from core.db.encrypted_fields import decrypt_value
from tenant.models import Tenant
from tests.utils.authenticators import (
    APP,
    CODES,
    in_the_form_before,
    raw_rows,
    row_of,
    under_another_key,
)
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

    def test_both_forms_end_up_readable_with_only_the_new_key(self, settings):
        (new,) = settings.FIELD_ENCRYPTION_KEYS
        older, before, current = (self._person() for _ in range(3))
        old = under_another_key(older[0], APP, CODES)
        in_the_form_before(before[0])
        untouched = raw_rows(current[0])
        settings.FIELD_ENCRYPTION_KEYS = [new, old]

        output = _run()

        assert (
            "Authenticators in 1 schema(s): re-encrypted 2, encrypted 2 that "
            "were not yet; 2 already under the primary key.\n"
        ) in output
        settings.FIELD_ENCRYPTION_KEYS = [new]
        for person, secret, codes in (older, before, current):
            assert decrypt_value(row_of(person, APP).data["secret"]) == secret
            assert row_of(person, CODES).data["used_mask"] == 1
            assert row_of(person, CODES).wrap().get_unused_codes() == codes[1:]
            assert secret not in output
        assert raw_rows(current[0]) == untouched

        again = _run()
        assert (
            "re-encrypted 0, encrypted 0 that were not yet; 6 already" in again
        )

    def test_one_no_key_opens_stops_it_before_anything_is_written(
        self, settings, rotated_setup
    ):
        """The tenant's own secrets, which are readable, stay as they are."""
        tenant, _old, _new = rotated_setup
        (before, *_), (lost, *_) = self._person(), self._person()
        in_the_form_before(before)
        under_another_key(lost, CODES)
        stored = raw_rows(before), raw_rows(lost)
        tenant_token = _raw(tenant, "stripe_secret_key_encrypted")
        seed = row_of(lost, CODES)

        with pytest.raises(CommandError) as refused:
            _run()

        assert str(refused.value).startswith(
            f"Schema public, authenticator {seed.pk}: "
        )
        assert seed.data["seed"] not in str(refused.value)
        assert (raw_rows(before), raw_rows(lost)) == stored
        assert _raw(tenant, "stripe_secret_key_encrypted") == tenant_token
