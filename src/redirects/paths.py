"""How a redirect's addresses are read, and which redirect answers a path.

The storefront reads a request by the same rules; the cases both sides run
are ``tests/fixtures/redirects/redirect-cases.json``.

A *source* is stored as a path percent-decoded, lower case, Unicode NFC, with
no trailing slash and no query. A *target* is stored as it was written
(``/path?query#fragment``, its case kept) and sent as ASCII
(``encode_target``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping
from urllib.parse import quote, unquote_to_bytes, urlsplit, urlunsplit

from core.utils.tenant_urls import (
    STOREFRONT_DEFAULT_LOCALE,
    STOREFRONT_LOCALES,
)

#: The language prefixes a storefront path can start with.
PREFIXES: tuple[str, ...] = tuple(
    f"/{code}"
    for code in STOREFRONT_LOCALES
    if code != STOREFRONT_DEFAULT_LOCALE
)

_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def has_bad_escape(value: str) -> bool:
    """Whether *value* has a ``%`` that starts no two-digit escape."""
    return _BAD_ESCAPE.search(value) is not None


def decode(path: str) -> str | None:
    """*path* percent-decoded once, or ``None`` when it is not valid: a
    stray ``%``, bytes that are not UTF-8, or a control character."""
    if has_bad_escape(path):
        return None
    try:
        decoded = unquote_to_bytes(path).decode("utf-8")
    except UnicodeError:
        return None
    if any(unicodedata.category(char) == "Cc" for char in decoded):
        return None
    return decoded


def normalise(raw: str) -> str | None:
    """The form a source is stored in and a request is looked up by, or
    ``None`` for something that is no path."""
    path = re.split(r"[?#]", raw, maxsplit=1)[0]
    if not path.startswith("/"):
        return None
    decoded = decode(path)
    if decoded is None:
        return None
    return unicodedata.normalize("NFC", decoded.lower()).rstrip("/") or "/"


def editable(path: str) -> str:
    """A stored source written so that reading it gives it back: what
    ``normalise`` would take for a code, a query or a space is encoded."""
    return "".join(
        quote(char) if char in "%?#" or char.isspace() else char
        for char in path
    )


def split_prefix(path: str) -> tuple[str, str]:
    """A normalised path as (language prefix or "", the rest)."""
    for prefix in PREFIXES:
        if path == prefix or path.startswith(f"{prefix}/"):
            return prefix, path.removeprefix(prefix) or "/"
    return "", path


def add_prefix(prefix: str, target: str) -> str:
    """*target* in the language of *prefix*; a target that names a language
    keeps its own."""
    parts = urlsplit(target)
    if split_prefix(normalise(parts.path) or "/")[0]:
        return target
    path = prefix if parts.path == "/" else f"{prefix}{parts.path}"
    return urlunsplit(parts._replace(path=path))


def with_query(target: str, query: str) -> str:
    """*target* with *query* joined after its own."""
    parts = urlsplit(target)
    joined = "&".join(part for part in (parts.query, query) if part)
    return urlunsplit(parts._replace(query=joined))


def answering(redirects: Mapping[str, str], path: str) -> str | None:
    """The source of *redirects* that answers the normalised *path*.

    A source that names the path wins; otherwise a source without a
    language prefix answers under each prefix. A source that names a
    language answers that address alone.
    """
    if path in redirects:
        return path
    prefix, rest = split_prefix(path)
    if prefix and not split_prefix(rest)[0] and rest in redirects:
        return rest
    return None


def lookup(
    redirects: Mapping[str, str], path: str, *, served: Collection[str]
) -> str | None:
    """Where *redirects* (source to target) send the normalised *path*.

    A source answering under a language prefix gives the target that prefix
    when the store serves the language (*served*, its prefixes); a store
    that does not has no page there.
    """
    source = answering(redirects, path)
    if source is None:
        return None
    prefix = split_prefix(path)[0]
    if source == path or prefix not in served:
        return redirects[source]
    return add_prefix(prefix, redirects[source])


def landings(
    redirects: Mapping[str, str], source: str, *, served: Collection[str]
) -> list[str]:
    """Every normalised path the redirect of *source* sends a visitor to: in
    a language that has its own redirect for the address it is not asked."""
    target = redirects[source]
    targets = [target]
    if not split_prefix(source)[0]:
        targets += [
            add_prefix(prefix, target) if prefix in served else target
            for prefix in PREFIXES
            if f"{prefix}{source}" not in redirects
        ]
    return list(dict.fromkeys(normalise(to) or "/" for to in targets))


def encode_target(reference: str) -> str:
    """*reference* as ASCII, keeping every escape it already has."""
    return quote(reference, safe="!#$%&'()*+,/:;=?@[]")
