"""Stored addresses are matched through ``same_mailbox``, never ``iexact``.

``iexact`` compares ``UPPER()`` under the database's collation, which also
folds some non-ASCII letters into ASCII ones, so two different mailboxes
compare equal. ``core.utils.email.SameMailbox`` folds ASCII letters only.

This scans the application source for an ``__iexact`` lookup on a field
whose name contains ``email``, written out or built in an f-string
(``f"{email_field}__iexact"``). It does not catch a lookup name built any
other way, or an email column under a name without ``email`` in it.
"""

from __future__ import annotations

import re
from pathlib import Path

from django.conf import settings

_EMAIL_IEXACT = re.compile(r"email[\w}]*__iexact")


def test_no_email_field_is_matched_with_iexact():
    src = Path(settings.SRC_DIR)
    hits = [
        f"{path.relative_to(src)}:{number}: {line.strip()}"
        for path in sorted(src.rglob("*.py"))
        if "migrations" not in path.parts
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if _EMAIL_IEXACT.search(line)
    ]

    assert hits == []
