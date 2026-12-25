"""The residual scan: the guarantee that nothing scrubbed is left behind.

The rules in ``rules.py`` say what to replace; they cannot say what they
forgot. So before a run finishes, every original e-mail address, phone
number, IP address and full name it replaced is collected (``Canaries``),
and then EVERY text, JSON and inet column of EVERY table in EVERY schema
is read and searched for them — including the tables no rule mentions.
Any hit fails the run, and ``staging-refresh.sh`` throws the database
away.

The scan reports ``schema.table.column`` and a count, never the value:
the log of a run that found a leak must not become the leak.

Rewriting a ``TEXT``, ``JSON`` or ``REFERENCE`` column reads it through
``Canaries`` too (``redaction.py``), so what this scan would find in one is
already replaced; a hit is a column no rule names. The rewrite looks for
every original. The scan leaves out the ones that are also kept or also a
fake (``Canaries.without``), which it cannot tell from a leak.

What it can and cannot see: tokens with a shape (an address, a number, an
IP, a "First Last" pair). Addresses and VAT numbers are replaced by the
rules but not searched for — a street name or nine digits is too common
a string to fail a refresh over.
"""

from __future__ import annotations

import copy
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise
from uuid import UUID

import phonenumbers
from django.conf import settings
from django.db import connection

from core.utils.redaction import phone_spans, with_plain_spaces
from devtools.anonymise.redaction import EMAIL_RE

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# A word with its accents, composed or written as combining marks.
_WORD_RE = re.compile(r"[\w\u0300-\u036f]+")
_SCANNED_TYPES = (
    "character varying",
    "text",
    "json",
    "jsonb",
    "inet",
    "citext",
    "uuid",
    "ARRAY",
)
_JSON_TYPES = frozenset({"json", "jsonb"})
#: A backslash with what it escapes, so an escaped backslash is read whole.
_JSON_ESCAPE_RE = re.compile(r"\\(.)")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,}")
#: A UUID, also one glued to a prefix (``offline_<uuid>``) or written
#: without its dashes.
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[0-9a-f]{32}",
    re.IGNORECASE,
)
# A shorter national number is too common a string to fail a refresh over.
_MIN_PHONE_DIGITS = 8
_NOT_DIGIT_RE = re.compile(r"\D+")
_MIN_NAME_LENGTH = 7
_MIN_NAME_PART = 3
_CHUNK = 2000


def normalise(text: str) -> str:
    """Case, accent and final-sigma insensitive form of ``text``."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in folded if unicodedata.category(c) != "Mn")


_normalise_word = lru_cache(maxsize=1 << 16)(normalise)


def national_numbers(text: str) -> set[str]:
    """The national numbers ``text`` can be read as, parsed in each served
    region, so ``+30 69…`` and ``69…`` are one number and so are
    ``+357 99 123456``, ``99123456`` and ``35799123456``."""
    text = with_plain_spaces(text)
    found: set[str] = set()
    for region in settings.PHONENUMBER_SERVED_REGIONS:
        try:
            number = phonenumbers.parse(text, region)
        except phonenumbers.NumberParseException:
            continue
        national = str(number.national_number)
        if len(national) >= _MIN_PHONE_DIGITS:
            found.add(national)
    return found


def _holds_any(text: str, endings: set[str]) -> bool:
    """Whether the digits of ``text``, whatever stands between them, hold one
    of ``endings`` (each ``_MIN_PHONE_DIGITS`` long)."""
    digits = _NOT_DIGIT_RE.sub("", text)
    return any(
        digits[start : start + _MIN_PHONE_DIGITS] in endings
        for start in range(len(digits) - _MIN_PHONE_DIGITS + 1)
    )


@dataclass
class Canaries:
    """The original values a run replaced, by shape."""

    emails: set[str] = field(default_factory=set)
    phones: set[str] = field(default_factory=set)
    ips: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)
    # Bearer UUIDs and codes, valid on production: matched as whole tokens.
    tokens: set[str] = field(default_factory=set)

    def add_email(self, value: str) -> None:
        self.emails.add(value.strip().casefold())

    def add_phone(self, value: str) -> None:
        self.phones |= national_numbers(value)

    def add_token(self, value: str) -> None:
        self.tokens.add(value.strip().casefold())

    def add_ip(self, value: str) -> None:
        self.ips.add(value.strip())

    def add_name(self, *parts: str) -> None:
        """Remember a person's name as the word pairs a scan can match.

        A scan reads text two words at a time, so a three-word name is
        stored as its adjacent pairs plus first-and-last, each in both
        orders. A pair whose words are too short is too common to search.
        """
        words = normalise(" ".join(parts)).split()
        pairs = set(pairwise(words))
        if len(words) > 2:
            pairs.add((words[0], words[-1]))
        for first, second in pairs:
            if (
                len(first) >= _MIN_NAME_PART
                and len(second) >= _MIN_NAME_PART
                and len(first) + len(second) + 1 >= _MIN_NAME_LENGTH
            ):
                self.names.add(f"{first} {second}")
                self.names.add(f"{second} {first}")

    def without(self, values: set[str]) -> Canaries:
        """A copy less what is legitimately present afterwards.

        Used for the fakes themselves (a real "Γιώργος Παπαδόπουλος" and a
        generated one are the same string) and for what staging keeps. Each
        value is read as the scan reads a column, so an address, a number
        or a name inside a longer value ("ΑΦΟΙ Παππά, info@…") counts too.

        libphonenumber is asked only about a value holding the last digits of
        a replaced number: there are several values for each row, nearly all
        names and ids, and asking about each took most of this method's time.
        One missed that way is still searched for, so it can only refuse a
        run, never hide a leak.
        """
        rest = copy.deepcopy(self)
        endings = {phone[-_MIN_PHONE_DIGITS:] for phone in self.phones}
        for value in values:
            rest.emails -= {m.casefold() for m in EMAIL_RE.findall(value)}
            rest.ips -= set(_IPV4_RE.findall(value))
            rest.tokens.discard(value.strip().casefold())
            if _holds_any(value, endings):
                for start, end in phone_spans(value):
                    rest.phones -= national_numbers(value[start:end])
                rest.phones -= national_numbers(value)
            words = [_normalise_word(w) for w in _WORD_RE.findall(value)]
            for first, second in pairwise(words):
                rest.names -= {f"{first} {second}", f"{second} {first}"}
        return rest

    def is_phone(self, candidate: str, _first_group: str) -> bool:
        """Whether a window of digit groups is one of the phones replaced."""
        return bool(national_numbers(candidate) & self.phones)

    def token_spans(self, text: str) -> list[tuple[int, int]]:
        """Where a replaced bearer value stands in ``text``: a whole token,
        or a UUID inside a longer one."""
        if not self.tokens:
            return []
        spans: list[tuple[int, int]] = []
        for match in _TOKEN_RE.finditer(text):
            if match.group().casefold() in self.tokens:
                spans.append(match.span())
                continue
            spans.extend(
                inner.span()
                for inner in UUID_RE.finditer(text, *match.span())
                if str(UUID(inner.group())) in self.tokens
            )
        return spans

    def ip_spans(self, text: str) -> list[tuple[int, int]]:
        """Where a replaced IP address stands in ``text``."""
        if not self.ips:
            return []
        return [
            match.span()
            for match in _IPV4_RE.finditer(text)
            if match.group() in self.ips
        ]

    def replaced_phone_spans(self, text: str) -> list[tuple[int, int]]:
        """Where a replaced phone number stands in ``text``."""
        return phone_spans(text, self.is_phone) if self.phones else []

    def name_spans(self, text: str) -> list[tuple[int, int]]:
        """Where a replaced name stands in ``text``, a longer name (three
        words, two overlapping pairs) as one span."""
        if not self.names:
            return []
        spans: list[tuple[int, int]] = []
        for first, second in pairwise(_WORD_RE.finditer(text)):
            pair = (
                f"{_normalise_word(first.group())} "
                f"{_normalise_word(second.group())}"
            )
            if pair not in self.names:
                continue
            if spans and spans[-1][1] > first.start():
                spans[-1] = (spans[-1][0], second.end())
            else:
                spans.append((first.start(), second.end()))
        return spans

    def __bool__(self) -> bool:
        return bool(
            self.emails or self.phones or self.ips or self.names or self.tokens
        )


def _hits(text: str, canaries: Canaries) -> Counter[str]:
    found: Counter[str] = Counter()
    for match in EMAIL_RE.findall(text):
        if match.casefold() in canaries.emails:
            found["email"] += 1
    for kind, spans in (
        ("ip", canaries.ip_spans(text)),
        ("phone", canaries.replaced_phone_spans(text)),
        ("token", canaries.token_spans(text)),
        ("name", canaries.name_spans(text)),
    ):
        if spans:
            found[kind] += len(spans)
    return found


def _columns(schema: str) -> dict[str, list[tuple[str, str]]]:
    """``{table: [(column, data_type)]}`` for the scanned types."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.table_name, c.column_name, c.data_type
            FROM information_schema.columns c
            JOIN information_schema.tables t
              ON t.table_schema = c.table_schema
             AND t.table_name = c.table_name
            WHERE c.table_schema = %s
              AND t.table_type = 'BASE TABLE'
              AND c.data_type = ANY(%s)
            ORDER BY c.table_name, c.ordinal_position
            """,
            [schema, list(_SCANNED_TYPES)],
        )
        columns: dict[str, list[tuple[str, str]]] = {}
        for table, column, data_type in cursor.fetchall():
            columns.setdefault(table, []).append((column, data_type))
    return columns


def _readable(value: str, data_type: str) -> str:
    """A column's text as a person reads it.

    JSON writes a line break or a tab as a backslash and a letter, and that
    letter would join the word after it: ``\\nmaria@…`` is no address of maria.
    """
    if data_type not in _JSON_TYPES:
        return value
    return _JSON_ESCAPE_RE.sub(
        lambda match: " " if match[1] in "bfnrt" else match[0], value
    )


def scan_schema(schema: str, canaries: Canaries) -> Counter[str]:
    """Search every scanned column of ``schema``; ``{where: hits}``."""
    results: Counter[str] = Counter()
    quote = connection.ops.quote_name
    for table, columns in _columns(schema).items():
        selected = ", ".join(f"{quote(c)}::text" for c, _ in columns)
        sql = f"SELECT {selected} FROM {quote(schema)}.{quote(table)}"
        with connection.chunked_cursor() as cursor:
            cursor.execute(sql)
            while rows := cursor.fetchmany(_CHUNK):
                for row in rows:
                    for (column, data_type), value in zip(
                        columns, row, strict=True
                    ):
                        if not value:
                            continue
                        text = _readable(value, data_type)
                        for kind, count in _hits(text, canaries).items():
                            results[f"{schema}.{table}.{column} ({kind})"] += (
                                count
                            )
    return results
