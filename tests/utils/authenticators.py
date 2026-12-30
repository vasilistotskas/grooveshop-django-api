"""Authenticator rows as the database holds them, and in the forms a release
meets: the one written now, the one the release before writes, and one whose
key is gone.
"""

from __future__ import annotations

from allauth.mfa.models import Authenticator
from cryptography.fernet import Fernet
from django.db import connection
from django.test import override_settings

from core.authenticator_secrets import with_secrets
from core.db.encrypted_fields import decrypt_value, encrypt_value

APP = Authenticator.Type.TOTP
CODES = Authenticator.Type.RECOVERY_CODES
PASSKEY = Authenticator.Type.WEBAUTHN


def row_of(user, kind: str) -> Authenticator:
    return Authenticator.objects.get(user_id=user.pk, type=kind)


def raw_rows(user) -> str:
    """Every ``data`` of *user*'s rows in the bound schema, as text."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT data::text FROM mfa_authenticator WHERE user_id = %s "
            "ORDER BY id",
            [user.pk],
        )
        return "\n".join(data for (data,) in cursor.fetchall())


def in_the_form_before(user) -> dict[str, str]:
    """Store *user*'s secrets as the release before writes them, and return
    them by the name they are stored under."""
    plain = {}
    for row in Authenticator.objects.filter(user_id=user.pk):
        row.data = with_secrets(row.data, decrypt_value)
        row.save(update_fields=["data"])
        plain |= {
            name: row.data[name]
            for name in ("secret", "seed") & row.data.keys()
        }
    return plain


def under_another_key(user, *kinds: str) -> str:
    """Encrypt the secrets of *user*'s rows of *kinds* with a key the settings
    do not hold, and return it: listed after the primary key it is an older
    key, left out it is a lost one."""
    key = Fernet.generate_key().decode()
    for kind in kinds:
        row = row_of(user, kind)
        plain = with_secrets(row.data, decrypt_value)
        with override_settings(FIELD_ENCRYPTION_KEYS=[key]):
            row.data = with_secrets(plain, encrypt_value)
        row.save(update_fields=["data"])
    return key


def add_passkey(user) -> dict:
    """A passkey's row, with what allauth stores of one."""
    data = {
        "name": "Laptop",
        "credential": {"id": "gAAAAA-not-a-secret", "type": "public-key"},
    }
    Authenticator.objects.create(user=user, type=PASSKEY, data=data)
    return data
