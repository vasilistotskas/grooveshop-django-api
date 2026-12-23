from __future__ import annotations

import string

from disposable_email_domains import blocklist as DISPOSABLE_BLOCKLIST
from django.db.models import Func, Lookup

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def normalise_address(address: str) -> str:
    """*address* as it is stored: a domain with a non-ASCII letter is
    lower-cased, and everything else is kept as it is.

    DNS does not tell a domain's letter case apart, and allauth and
    Django store an account's domain lower-cased, so a guest row written
    with ``@Éxample.gr`` must not become a mailbox of its own.
    ``core.signals.address`` applies this to every ``EmailField`` a model
    saves."""
    local, at, domain = address.rpartition("@")
    if domain.isascii():
        return address
    # ``str.lower`` on the domain as one string, never letter by letter:
    # which small sigma a capital one becomes depends on the letters
    # around it, and it has to be the one allauth stored.
    return local + at + domain.lower()


def fold_mailbox(address: str) -> str:
    """*address* in the form two spellings of one mailbox share:
    ``normalise_address``, then its ASCII letters lower-cased.

    Before the ``@`` only ASCII letters fold, never through ``str.lower`` or
    ``str.casefold``, whose mappings reach beyond ASCII: two addresses
    that differ there in any non-ASCII letter are two mailboxes.
    ``SameMailbox`` is the same rule in SQL."""
    return normalise_address(address).translate(_ASCII_LOWER)


def is_same_mailbox(given: object, address: str) -> bool:
    """Whether *given*, as a caller typed it, is *address*: surrounding
    space and the case ``fold_mailbox`` folds aside. A missing or empty
    value is no mailbox."""
    if not isinstance(given, str):
        return False
    typed = given.strip()
    return bool(typed) and fold_mailbox(typed) == fold_mailbox(address)


class AsciiLower(Func):
    """``LOWER`` under the "C" collation, which lower-cases ASCII letters
    only: ``fold_mailbox`` for a stored address. ``SameMailbox`` compares
    with it and a unique index over addresses is built on it."""

    template = 'LOWER((%(expressions)s)::text COLLATE "C")'


class SameMailbox(Lookup):
    """``<email field>__same_mailbox=<address>``: the field holds the same
    mailbox as *address*, compared as ``fold_mailbox`` compares them.

    Every query that matches a stored address against another one uses
    this, never ``__iexact`` (``tests/unit/core/test_email_match_guard.py``).
    Both sides go through ``AsciiLower``'s SQL; the rest of ``fold_mailbox``
    is already true of a stored address (``normalise_address``) and is
    applied to a given one here.
    Registered on ``EmailField`` in ``CoreConfig.ready``."""

    lookup_name = "same_mailbox"

    def get_prep_lookup(self):
        given = super().get_prep_lookup()
        if isinstance(given, str):
            return normalise_address(given)
        return given

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        sql = " = ".join(
            AsciiLower.template % {"expressions": side} for side in (lhs, rhs)
        )
        return sql, (*lhs_params, *rhs_params)


def is_disposable_domain(domain: str) -> bool:
    domain = domain.lower()
    if domain in DISPOSABLE_BLOCKLIST:
        return True
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in DISPOSABLE_BLOCKLIST:
            return True
    return False
