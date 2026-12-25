"""Remove known values (a person's email, name, phone, the text they typed)
from free text that copied them, for GDPR erasure (``order.privacy`` and
the carriers' ``erase_recipient_data``).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import phonenumbers
from django.conf import settings

REDACTED = "[deleted]"
#: A match starts only where a run of address characters starts, and the
#: run is never given back: scanning a long run with no ``@`` stays linear
#: (CodeQL py/polynomial-redos). The leftmost match is the same as without.
_EMAIL_ADDRESS = re.compile(r"(?<![\w.+-])[\w.+-]++@[\w-]+(?:\.[\w-]+)+")
# Shorter values (a two-letter name) would match unrelated text.
MIN_REDACTED_LENGTH = 6
# A copy cut at its column's length ends with the start of the value; one
# this short is never cut there, so it is only matched whole.
_MIN_CUT_TEXT = 32

#: A date, never part of a phone number: ``12/05/2026``, ``17.10.26``,
#: ``2026-10-17``. Masked before the runs are read, so a phone next to a
#: date is still found and the date is left as it is. Only a date that stands
#: alone: one inside a longer chain joined by its own separator is the middle
#: of a phone written in pairs (``69.41.23.45.67``, ``2310-23-45-67``).
_DATE_RE = re.compile(
    "|".join(
        rf"(?<!\d)(?<!\d{sep})\d{{1,2}}{sep}\d{{1,2}}{sep}(?:\d{{4}}|\d{{2}})"
        rf"(?!{sep}?\d)"
        for sep in ("/", r"\.", "-")
    )
    + r"|(?<!\d)(?<!\d-)\d{4}-\d{1,2}-\d{1,2}(?!-?\d)"
)
#: The separators a phone is written with: spaces, brackets, dots, slashes
#: and every dash libphonenumber accepts (``‐`` to ``―`` included).
PHONE_SEPARATORS = r"\s()./\-‐-―"
#: A run of digit groups joined by those separators. It starts only where a
#: run of ``(``/``+`` starts, which it never gives back, so a long run of them
#: with no digit is read once (CodeQL py/polynomial-redos).
_RUN_RE = re.compile(
    rf"(?<![(+])[(+]*+\d[\d{PHONE_SEPARATORS}]*\d|(?<![(+])[(+]*+\d"
)
#: One group of a run, with the ``+`` or ``(`` it may start with.
_GROUP_RE = re.compile(r"[(+]*\d+")
#: The most groups one phone number is written in (``+30 69 4 123 45 67``).
_MAX_GROUPS = 6


#: One character for one, so a span found in the result is one in the text.
_WHITESPACE_RE = re.compile(r"\s")


def with_plain_spaces(text: str) -> str:
    """``text`` with each line break or tab as a space: libphonenumber reads
    no number across one (``694`` at the end of a line, the rest below)."""
    return _WHITESPACE_RE.sub(" ", text)


def _is_phone(candidate: str, first_group: str) -> bool:
    """Whether ``candidate`` is one valid phone number of a served region.

    It is written in local form in one of ``PHONENUMBER_SERVED_REGIONS``
    (Greek ``6941234567``, Cypriot ``99123456``), or with its country
    code, which any country's number may carry.

    A country code written without ``+`` or ``00`` counts only inside the
    number's first group (``306941234567``): standing apart (``30`` in
    ``Ερμού 30 6941234567``) it is a street number or the end of a time,
    and the phone is the window that starts at the next group.
    """
    return any(
        _is_phone_in(candidate, first_group, region)
        for region in settings.PHONENUMBER_SERVED_REGIONS
    )


def _is_phone_in(candidate: str, first_group: str, region: str) -> bool:
    try:
        number = phonenumbers.parse(candidate, region, keep_raw_input=True)
    except phonenumbers.NumberParseException:
        return False
    if (
        number.country_code_source
        == phonenumbers.CountryCodeSource.FROM_NUMBER_WITHOUT_PLUS_SIGN
        and re.sub(r"\D", "", first_group) == str(number.country_code)
    ):
        return False
    return phonenumbers.is_valid_number(number)


def _close_bracket(text: str, start: int, end: int) -> int:
    """``end``, moved past a ``)`` that closes a ``(`` inside the span."""
    span = text[start:end]
    if span.count("(") > span.count(")") and text[end : end + 1] == ")":
        return end + 1
    return end


def phone_spans(
    text: str, is_match: Callable[[str, str], bool] = _is_phone
) -> list[tuple[int, int]]:
    """``(start, end)`` of every phone number written in ``text``.

    ``is_match(candidate, first_group)`` decides whether a window of digit
    groups is the number sought; by default, any valid phone number. The
    staging scan passes its own, to find the numbers it replaced.

    libphonenumber decides what a phone number is (``is_valid_number`` in
    any region the platform serves, or any country's international form);
    finding the spans is done here. Its ``PhoneNumberMatcher`` drops a
    whole candidate that looks like a date (``2101234567 12/05/2026``) and
    does not split two numbers joined by a hyphen
    (``6944123456-2101234567``), and both would stay in the staging copy.
    So dates are masked first, and in each run of digit groups the longest
    window of groups that is a valid number is taken, left to right.

    It errs towards privacy: any digits that form a valid number of a
    served region are replaced, a Greek personal number (``70…``) included.
    Dates, prices, order numbers, SKUs and ACS vouchers (``72…`` to ``79…``)
    that are not valid numbers are left as they are. Cyprus numbers have
    eight digits, and about one in seven eight-digit strings is a valid one
    (``22…`` to ``26…``, ``77…``, ``8x…``, ``9x…``): such a reference is
    replaced too, the price of finding a local Cypriot number at all.
    """
    text = with_plain_spaces(text)
    masked = _DATE_RE.sub(lambda match: "\0" * len(match.group()), text)
    spans: list[tuple[int, int]] = []
    for run in _RUN_RE.finditer(masked):
        groups = [
            (run.start() + group.start(), run.start() + group.end())
            for group in _GROUP_RE.finditer(run.group())
        ]
        index = 0
        while index < len(groups):
            for stop in range(min(len(groups), index + _MAX_GROUPS), index, -1):
                start, end = groups[index][0], groups[stop - 1][1]
                if is_match(text[start:end], text[slice(*groups[index])]):
                    spans.append((start, _close_bracket(text, start, end)))
                    index = stop
                    break
            else:
                index += 1
    return spans


def first_contact_detail(text: str) -> str | None:
    """The first email address in ``text``, else its first phone number, as
    written; ``None`` with neither."""
    if email := _EMAIL_ADDRESS.search(text):
        return email.group()
    for start, end in phone_spans(text):
        return text[start:end]
    return None


def contains_contact_details(text: str) -> bool:
    """Whether ``text`` contains an email address or a phone number."""
    return first_contact_detail(text) is not None


def _replace_phones(text: str, replacement: str) -> str:
    parts: list[str] = []
    cursor = 0
    for start, end in phone_spans(text):
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def redaction_texts(*values: object) -> list[str]:
    """The *values* worth searching for, longest first (a name inside a
    longer reason goes with the reason)."""
    texts = {
        str(value)
        for value in values
        if value and len(str(value)) >= MIN_REDACTED_LENGTH
    }
    return sorted(texts, key=len, reverse=True)


def redact(
    value: Any,
    texts: list[str],
    *,
    emails: bool = False,
    phones: bool = False,
) -> Any:
    """*value* (a string, or JSON holding strings) with each of *texts*
    replaced by ``REDACTED``, also where a column's length cut one short,
    with *emails*, every email address it names, and with *phones*, every
    phone number ``phone_spans`` finds. Keys of JSON objects are left alone."""
    if isinstance(value, dict):
        return {
            key: redact(item, texts, emails=emails, phones=phones)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            redact(item, texts, emails=emails, phones=phones) for item in value
        ]
    if not isinstance(value, str):
        return value
    for text in texts:
        value = _without(value, text)
    if emails:
        value = _EMAIL_ADDRESS.sub(REDACTED, value)
    if phones:
        value = _replace_phones(value, REDACTED)
    return value


def _without(value: str, text: str) -> str:
    if text in value:
        return value.replace(text, REDACTED)
    for length in range(len(text) - 1, _MIN_CUT_TEXT - 1, -1):
        if value.endswith(text[:length]):
            return value[:-length] + REDACTED
    return value
