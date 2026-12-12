"""A size named by a piece of text: a ``Content-Length`` header.

A size is compared with a limit, and one longer than any integer a limit can
be is over every limit: unlike an id, it is never refused for being large.
``int()`` raises ``ValueError`` for a decimal string of more than
``sys.get_int_max_str_digits()`` digits, so the text is bounded by its length
before it is converted.
"""

from __future__ import annotations

from core.utils.ids import MAX_ID

_MAX_ID_DIGITS = len(str(MAX_ID))


def parse_size(text: str) -> int | None:
    """The number of bytes *text* spells (ASCII digits only), at most
    ``MAX_ID``, or ``None`` when it is not a number. A run of digits longer
    than ``MAX_ID`` is ``MAX_ID``, without being converted."""
    if not (text.isascii() and text.isdigit()):
        return None
    significant = text.lstrip("0")
    if len(significant) > _MAX_ID_DIGITS:
        return MAX_ID
    return min(int(significant or "0"), MAX_ID)
