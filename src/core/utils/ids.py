"""A number named by a piece of text: a record id, a revision.

``int()`` raises ``ValueError`` for a decimal string of more than
``sys.get_int_max_str_digits()`` digits (4300 by default), so converting what
a visitor typed before checking its length answers 500 to a long enough run
of digits. Every place that turns such text into a primary key or a counter
reads it here. A size that may exceed what an integer holds is
``core.utils.sizes.parse_size``.
"""

from __future__ import annotations

#: The largest primary key: a bigint.
MAX_ID = 2**63 - 1

_MAX_ID_DIGITS = len(str(MAX_ID))


def parse_count(text: str) -> int | None:
    """The whole number from 0 to a bigint that *text* spells (ASCII digits
    only), or ``None`` when it is not one: other characters, or more than a
    bigint holds. A long run of digits is refused by its length, before it is
    converted."""
    if not (text.isascii() and text.isdigit()) or len(text) > _MAX_ID_DIGITS:
        return None
    value = int(text)
    return value if value <= MAX_ID else None


def parse_id(text: str) -> int | None:
    """The positive record id *text* spells, or ``None`` (see
    :func:`parse_count`; zero is no id)."""
    return parse_count(text) or None
