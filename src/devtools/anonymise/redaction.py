"""Rewrite personal values inside free text and JSON documents.

Carrier requests, audit envelopes and error messages carry a recipient's
name, phone and address under keys nobody listed in advance. Two layers:

* **by key** — a JSON key that names a person's data (``Recipient_Name``,
  ``email``, ``address_line_1``) has its value replaced by the matching
  fake, whatever the document's shape;
* **by value** — every string, keyed or not, has the row's own known
  originals (its e-mail, phone, full name) swapped for their fakes, and
  any e-mail address or phone number found in it (in any written form,
  validated by libphonenumber: ``_phone_spans``) rewritten.

Neither layer is the guarantee: ``scan.py`` is. This only makes the scan
find nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import phonenumbers
from django.conf import settings

from devtools.anonymise import fakes
from devtools.anonymise.rules import Kind

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

#: Pairs of (original, fake) known for the row being rewritten.
Known = Iterable[tuple[str, str]]

# Checked in order; the first token contained in the normalised key wins.
_KEY_KINDS: tuple[tuple[tuple[str, ...], Kind], ...] = (
    # Bearer values: replaced by the twin the rows themselves get.
    (("cartuuid", "orderuuid"), Kind.UUID),
    (("giftcardcode", "cardcode"), Kind.CODE),
    (("email", "mail"), Kind.EMAIL),
    (("phone", "mobile", "msisdn", "telephone"), Kind.PHONE),
    (("firstname", "givenname"), Kind.FIRST_NAME),
    (("lastname", "surname", "familyname"), Kind.LAST_NAME),
    (("useragent",), Kind.BLANK),
    (("ipaddress", "clientip", "remoteip"), Kind.IP),
    (("zip", "postal", "postcode"), Kind.ZIPCODE),
    # Before "street": a street number alone is not a street line.
    (("streetnumber", "streetno", "housenumber"), Kind.STREET_NUMBER),
    (("street", "address", "addr"), Kind.STREET_LINE),
    (("city", "town"), Kind.CITY),
    (("vat", "afm", "taxid", "taxnumber"), Kind.VAT_ID),
    (("company", "organisation", "organization"), Kind.COMPANY),
    (
        ("note", "comment", "remark", "message", "instruction"),
        Kind.FREE_TEXT,
    ),
)
# Keys that end in "name" but name a thing, not a person.
_NON_PERSON_NAME = (
    "file",
    "host",
    "product",
    "carrier",
    "station",
    "locker",
    "provider",
    "method",
    "event",
    "app",
    "schema",
    "store",
    "tenant",
    "service",
    "country",
    "region",
)


def _normalise_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def key_kind(key: str) -> Kind | None:
    """Which kind of personal value a JSON key names, if any."""
    norm = _normalise_key(key)
    if norm == "ip":
        return Kind.IP
    for tokens, kind in _KEY_KINDS:
        if any(token in norm for token in tokens):
            return kind
    if norm.endswith("name") and not any(
        word in norm for word in _NON_PERSON_NAME
    ):
        return Kind.FULL_NAME
    return None


def _fake_for(kind: Kind, subject: Any) -> str:
    person, place = subject.person, subject.place
    match kind:
        case Kind.EMAIL:
            return person.email
        case Kind.PHONE:
            return person.phone
        case Kind.FIRST_NAME:
            return person.first_name
        case Kind.LAST_NAME:
            return person.last_name
        case Kind.FULL_NAME:
            return person.full_name
        case Kind.BLANK:
            return ""
        case Kind.IP:
            return fakes.FAKE_IP
        case Kind.ZIPCODE:
            return place.zipcode
        case Kind.STREET_LINE:
            return f"{place.street} {place.street_number}"
        case Kind.STREET_NUMBER:
            return place.street_number
        case Kind.CITY:
            return place.city
        case Kind.VAT_ID:
            return place.vat_id
        case Kind.COMPANY:
            return place.company
        case _:
            return fakes.sentence(subject.person.key)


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
#: A run of digit groups joined by those separators.
_RUN_RE = re.compile(rf"[(+]*\d[\d{PHONE_SEPARATORS}]*\d|[(+]*\d")
#: One group of a run, with the ``+`` or ``(`` it may start with.
_GROUP_RE = re.compile(r"[(+]*\d+")
#: The most groups one phone number is written in (``+30 69 4 123 45 67``).
_MAX_GROUPS = 6


def _is_phone(candidate: str, first_group: str) -> bool:
    """Whether ``candidate`` is one valid phone number.

    A country code written without ``+`` or ``00`` counts only inside the
    number's first group (``306941234567``): standing apart (``30`` in
    ``Ερμού 30 6941234567``) it is a street number or the end of a time,
    and the phone is the window that starts at the next group.
    """
    try:
        number = phonenumbers.parse(
            candidate, settings.PHONENUMBER_DEFAULT_REGION, keep_raw_input=True
        )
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


def _phone_spans(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` of every phone number written in ``text``.

    libphonenumber decides what a phone number is (``is_valid_number`` in
    the store's default region, or any country's international form);
    finding the spans is done here. Its ``PhoneNumberMatcher`` drops a
    whole candidate that looks like a date (``2101234567 12/05/2026``) and
    does not split two numbers joined by a hyphen
    (``6944123456-2101234567``), and both would stay in the staging copy.
    So dates are masked first, and in each run of digit groups the longest
    window of groups that is a valid number is taken, left to right.

    It errs towards privacy: any digits that form a valid number of the
    region are replaced, a Greek personal number (``70…``) included. Dates,
    prices, order numbers, SKUs and ACS vouchers (``72…`` to ``79…``) are not
    valid numbers, so they are left as they are.
    """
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
                if _is_phone(text[start:end], text[slice(*groups[index])]):
                    spans.append((start, _close_bracket(text, start, end)))
                    index = stop
                    break
            else:
                index += 1
    return spans


def _replace_phones(text: str, replacement: str) -> str:
    """``text`` with every phone number in it replaced (``_phone_spans``)."""
    parts: list[str] = []
    cursor = 0
    for start, end in _phone_spans(text):
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def redact_text(text: str, subject: Any, known: Known = ()) -> str:
    """``text`` with the row's known values and any e-mail/phone replaced."""
    for original, fake in sorted(known, key=lambda p: -len(p[0])):
        if original:
            text = re.sub(re.escape(original), fake, text, flags=re.IGNORECASE)
    text = EMAIL_RE.sub(lambda m: fakes.email_for(m.group()), text)
    return _replace_phones(text, subject.person.phone)


def redact_json(value: Any, subject: Any, known: Known = ()) -> Any:
    """``value`` with personal keys replaced and every string rewritten."""
    if isinstance(value, dict):
        return {
            key: _redact_member(key, item, subject, known)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_json(item, subject, known) for item in value]
    if isinstance(value, str):
        return redact_text(value, subject, known)
    return value


def _redact_member(key: Any, item: Any, subject: Any, known: Known) -> Any:
    kind = key_kind(str(key))
    if kind is None or item in (None, "", [], {}):
        return redact_json(item, subject, known)
    if isinstance(item, dict | list):
        return redact_json(item, subject, known)
    if isinstance(item, bool):
        return item
    if kind is Kind.UUID:
        return str(fakes.remap_uuid(item))
    if kind is Kind.CODE:
        return fakes.remap_code(item)
    if isinstance(item, int | float) and kind is not Kind.PHONE:
        return item
    return _fake_for(kind, subject)
