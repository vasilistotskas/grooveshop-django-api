"""The secrets inside allauth's authenticator rows, and rewriting them where
they are.

``allauth.mfa`` keeps three things in ``Authenticator.data`` that let whoever
holds them make a valid code: the ``secret`` of an authenticator app, the
``seed`` its recovery codes are made from, and ``migrated_codes``, a list that
stands in for the seed where codes came from another system. They are stored as
Fernet tokens under the project's keys (``core.db.encrypted_fields``).
allauth hands each to ``core.adapter.MFAAdapter`` on its way in and out. What
rewrites rows that are stored goes through ``rewrite``: the migration that
converts them and ``manage.py rotate_tenant_secrets``.

**A rewrite changes the secrets and nothing else.** The same JSON says which
recovery codes are spent (``used_mask``), so an older copy written back would
make a spent code good again. ``rewrite`` therefore reads the row under its
lock, the one allauth takes to spend a code, and holds that lock for one row at
a time: a sign-in waits for one short write at most.

A passkey's row holds a public key and is never touched.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto
from typing import Any

from allauth.mfa.models import Authenticator
from django.db import transaction
from django.db.models import Q, QuerySet

from core.db.encrypted_fields import (
    DecryptionError,
    encrypt_value,
    rotate_value,
)

#: How every Fernet token begins (its version byte and the high bytes of its
#: time, in base64); neither a base32 secret nor a hexadecimal seed can.
_FERNET_TOKEN_PREFIX = "gAAAAA"

_TYPES = (Authenticator.Type.TOTP, Authenticator.Type.RECOVERY_CODES)
_SECRETS = ("secret", "seed")
_SECRET_LIST = "migrated_codes"


class AuthenticatorUnreadable(DecryptionError):
    """No configured key opens an authenticator's secret, so no code can be
    checked against it. Whoever asks is refused: a check that cannot run
    never lets anyone through."""


class Rewrite(Enum):
    """What ``rewrite`` did with a row."""

    #: Removed since it was listed.
    GONE = auto()
    UNCHANGED = auto()
    #: It held a secret that was not encrypted yet.
    ENCRYPTED = auto()
    #: Its secrets moved to the primary key.
    ROTATED = auto()


def is_encrypted(value: str) -> bool:
    return value.startswith(_FERNET_TOKEN_PREFIX)


def encrypted(value: str) -> str:
    """*value* as it is stored; one that is encrypted stays as it is, whatever
    its key."""
    return value if is_encrypted(value) else encrypt_value(value)


def under_primary_key(value: str) -> str:
    """*value* encrypted with the primary key, whatever it is now. Raises
    ``DecryptionError`` for a token no configured key opens."""
    return rotate_value(value) if is_encrypted(value) else encrypt_value(value)


def with_secrets(
    data: dict[str, Any], change: Callable[[str], str]
) -> dict[str, Any]:
    """*data* with *change* applied to each of its secrets."""
    fresh = dict(data)
    for name in _SECRETS:
        if name in data:
            fresh[name] = change(data[name])
    if data.get(_SECRET_LIST) is not None:
        fresh[_SECRET_LIST] = [change(code) for code in data[_SECRET_LIST]]
    return fresh


def rows_with_secrets(model: type[Authenticator]) -> QuerySet[Authenticator]:
    """The rows of the bound schema that hold a secret. *model* is a
    migration's own ``Authenticator`` or the current one."""
    return model.objects.filter(type__in=_TYPES)


def rows_holding(token: str) -> QuerySet[Authenticator]:
    """The rows of the bound schema in which *token* is stored: one at most,
    since no two tokens are equal."""
    return rows_with_secrets(Authenticator).filter(
        Q(data__secret=token)
        | Q(data__seed=token)
        | Q(data__migrated_codes__contains=[token])
    )


def rewrite(
    model: type[Authenticator], pk: int, change: Callable[[str], str]
) -> Rewrite:
    """Apply *change* to the secrets of row *pk*, read under its lock."""
    with transaction.atomic():
        row = rows_with_secrets(model).select_for_update().filter(pk=pk).first()
        if row is None:
            return Rewrite.GONE
        fresh = with_secrets(row.data, change)
        if fresh == row.data:
            return Rewrite.UNCHANGED
        complete = with_secrets(row.data, encrypted) == row.data
        row.data = fresh
        row.save(update_fields=["data"])
    return Rewrite.ROTATED if complete else Rewrite.ENCRYPTED
