from __future__ import annotations

import string

from disposable_email_domains import blocklist as DISPOSABLE_BLOCKLIST
from django.db.models import Lookup

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def fold_mailbox(address: str) -> str:
    """*address* in the form two spellings of one mailbox share: its ASCII
    letters lower-cased, every other character kept as it is.

    Only ASCII letters fold. ``str.lower``, ``str.casefold`` and the
    database's ``UPPER``/``LOWER`` under a linguistic collation also map
    some non-ASCII letters onto ASCII ones, which would make two different
    addresses one mailbox. ``SameMailbox`` is the same rule in SQL."""
    return address.translate(_ASCII_LOWER)


def is_same_mailbox(given: object, address: str) -> bool:
    """Whether *given*, as a caller typed it, is *address*: surrounding
    space and ASCII case aside (``fold_mailbox``). A missing or empty
    value is no mailbox."""
    if not isinstance(given, str):
        return False
    typed = given.strip()
    return bool(typed) and fold_mailbox(typed) == fold_mailbox(address)


class SameMailbox(Lookup):
    """``<email field>__same_mailbox=<address>``: the field holds the same
    mailbox as *address*, compared as ``fold_mailbox`` compares them.

    Every query that matches a stored address against another one uses
    this, never ``__iexact`` (``tests/unit/core/test_email_match_guard.py``).
    ``LOWER`` under the "C" collation lower-cases ASCII letters only.
    Registered on ``EmailField`` in ``CoreConfig.ready``."""

    lookup_name = "same_mailbox"

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        sql = (
            f'LOWER(({lhs})::text COLLATE "C") = '
            f'LOWER(({rhs})::text COLLATE "C")'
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
