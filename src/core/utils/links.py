"""Whether a plain text holds a link, for a text that may not carry one."""

from __future__ import annotations

import re
import unicodedata

#: A link without a scheme: ``www.``, ``mailto:`` or ``tel:`` at the start of
#: a word, or a host typed bare (``example.gr``, ``κατάστημα.ελ``): two or
#: more letters right after a dot, with no space. The host is ASCII, or ends
#: in one of the Greek top-level domains, so a Greek sentence typed without a
#: space after its full stop («Ευχαριστούμε.Το») is none. An English one is
#: taken for a link: the refusal quotes it, and a space settles it.
_BARE_LINK = re.compile(
    r"(?<!\w)(?:www\.|mailto:|tel:)\S+"
    r"|(?<![a-z0-9-])[a-z0-9-]++\.[a-z]{2,}(?![\w-])"
    r"|(?<![\w-])[\w-]++\.(?:ελ|ευ)(?![\w-])",
    re.IGNORECASE,
)


def first_link(text: str) -> str | None:
    """A link in ``text``, as written, or ``None``: the first word with a
    scheme (``https://``), else the first link without one. Full-width and
    other compatibility forms of the characters count as the plain ones."""
    text = unicodedata.normalize("NFKC", text)
    if "://" in text:
        return next(word for word in text.split() if "://" in word)
    found = _BARE_LINK.search(text)
    return found.group() if found else None
