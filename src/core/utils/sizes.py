"""A size named by a piece of text: a ``Content-Length`` header.

A size is compared with a limit, and one longer than any integer a limit can
be is over every limit: unlike an id, it is never refused for being large.
``int()`` raises ``ValueError`` for a decimal string of more than
``sys.get_int_max_str_digits()`` digits, so the text is bounded by its length
before it is converted.
"""

from __future__ import annotations

#: A size past this is this: no limit is larger (a bigint's maximum).
MAX_SIZE = 2**63 - 1

_MAX_SIZE_DIGITS = len(str(MAX_SIZE))


def parse_size(text: str) -> int | None:
    """The number of bytes *text* spells (ASCII digits only), at most
    ``MAX_SIZE``, or ``None`` when it is not a number. A run of digits longer
    than ``MAX_SIZE`` is ``MAX_SIZE``, without being converted."""
    if not (text.isascii() and text.isdigit()):
        return None
    significant = text.lstrip("0")
    if len(significant) > _MAX_SIZE_DIGITS:
        return MAX_SIZE
    return min(int(significant or "0"), MAX_SIZE)
