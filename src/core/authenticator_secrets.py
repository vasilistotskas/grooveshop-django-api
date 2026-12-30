"""The secrets inside allauth's authenticator rows, and moving them to
another key where they are.

Three values of ``Authenticator.data`` are encrypted with the project's keys
(``core.db.encrypted_fields``): the ``secret`` of an authenticator app, the
``seed`` of its recovery codes, and ``migrated_codes``, a list in place of the
seed for codes that came from another system. ``core.adapter.MFAAdapter``
encrypts and decrypts them for allauth; ``manage.py rotate_tenant_secrets``
goes through ``rotate``.

**A rotation changes the secrets and nothing else** of the JSON, which also
says which recovery codes are spent (``used_mask``). ``rotate`` reads the row
under its lock, the one allauth takes to spend a code, and holds that lock for
one row at a time: a sign-in waits for one short write at most.

A passkey's row holds a public key and is never touched.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto
from typing import Any

from allauth.mfa.models import Authenticator
from django.db import transaction
from django.db.models import Q, QuerySet

from core.db.encrypted_fields import DecryptionError, rotate_value

_TYPES = (Authenticator.Type.TOTP, Authenticator.Type.RECOVERY_CODES)
_SECRETS = ("secret", "seed")
_SECRET_LIST = "migrated_codes"


class AuthenticatorUnreadable(DecryptionError):
    """No configured key opens what is stored for an authenticator's secret,
    so no code can be checked against it. Whoever asks is refused: a check that
    cannot run never lets anyone through."""


class Rotation(Enum):
    """What ``rotate`` did with a row."""

    #: Removed since it was listed.
    GONE = auto()
    #: Under the primary key already.
    UNCHANGED = auto()
    ROTATED = auto()


def token(stored: object) -> str:
    """*stored* as the token it has to be. An authenticator always has a
    secret, where an empty field of a store is an unset one
    (``encrypted_fields.decrypt_value``)."""
    if not isinstance(stored, str) or not stored:
        raise DecryptionError("An authenticator's secret is not a token.")
    return stored


def rotated(stored: object) -> str:
    """The secret *stored*, encrypted with the primary key."""
    return rotate_value(token(stored))


def with_secrets(
    data: dict[str, Any], change: Callable[[Any], str]
) -> dict[str, Any]:
    """*data* with *change* applied to each of its secrets."""
    fresh = dict(data)
    for name in _SECRETS:
        if name in data:
            fresh[name] = change(data[name])
    if data.get(_SECRET_LIST) is not None:
        fresh[_SECRET_LIST] = [change(code) for code in data[_SECRET_LIST]]
    return fresh


def rows_with_secrets() -> QuerySet[Authenticator]:
    """The rows of the bound schema that hold a secret."""
    return Authenticator.objects.filter(type__in=_TYPES)


def rows_holding(stored: object) -> QuerySet[Authenticator]:
    """The rows of the bound schema in which *stored* is the value of a
    secret: one, for a token, since no two are equal."""
    return rows_with_secrets().filter(
        Q(data__secret=stored)
        | Q(data__seed=stored)
        | Q(data__migrated_codes__contains=[stored])
    )


def rotate(pk: int) -> Rotation:
    """Encrypt the secrets of row *pk*, read under its lock, with the primary
    key. Raises ``DecryptionError`` for one no configured key opens."""
    with transaction.atomic():
        row = rows_with_secrets().select_for_update().filter(pk=pk).first()
        if row is None:
            return Rotation.GONE
        fresh = with_secrets(row.data, rotated)
        if fresh == row.data:
            return Rotation.UNCHANGED
        row.data = fresh
        row.save(update_fields=["data"])
    return Rotation.ROTATED
