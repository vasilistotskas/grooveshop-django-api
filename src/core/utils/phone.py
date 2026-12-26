"""Whether a text a person typed is a phone number."""

from __future__ import annotations

import re

# Digits plus the punctuation phone numbers are written with, in any
# country: `+30 2310 924 440`, `(0030) 2310-924440 ext. 12` is not
# accepted — an extension goes in the message.
_PHONE_RE = re.compile(r"[0-9+()\-.\s]{5,30}")


def is_phone_text(text: str) -> bool:
    """Not a format check: an office number, a mobile and an international
    prefix are all valid, and the platform serves more than one country. It
    only refuses a phone field used as a second message body."""
    return _PHONE_RE.fullmatch(text) is not None
