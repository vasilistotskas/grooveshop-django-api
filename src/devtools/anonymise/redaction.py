"""Rewrite personal values inside free text and JSON documents.

Carrier requests, audit envelopes and error messages carry a recipient's
name, phone and address under keys nobody listed in advance. Two layers:

* **by key** — a JSON key that names a person's data (``Recipient_Name``,
  ``email``, ``address_line_1``) has its value replaced by the matching
  fake, whatever the document's shape;
* **by value** — every string, keyed or not, has the row's own known
  originals (its e-mail, phone, full name) swapped for their fakes, any
  e-mail address or phone number found in it (in any written form,
  validated by libphonenumber: ``core.utils.redaction.phone_spans``)
  rewritten, and every original the run replaced ANYWHERE (another
  customer's name, a cart's bearer UUID) replaced, found by the same
  ``Canaries`` the scan reads with.

Neither layer is the guarantee: ``scan.py`` is. This only makes the scan
find nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any
from uuid import UUID

from core.utils.redaction import phone_spans
from devtools.anonymise import fakes
from devtools.anonymise.rules import Kind
lazy from devtools.anonymise.scan import UUID_RE, Canaries

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
#: The length of a phone number stored as a JSON number: the shortest national
#: number the platform serves (Cyprus, 8 digits) to E.164's longest (15).
_PHONE_DIGITS = range(8, 16)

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
    # ACS's ``Recipient_Region`` is the recipient's city.
    (("city", "town", "recipientregion"), Kind.CITY),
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


# Keys that name a party of a parcel with no "name" in them: ACS answers
# ``recipient``, ``Parcel_Receiver`` and ``Parcel_Sender``.
_PARTIES = ("recipient", "receiver", "consignee", "sender")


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
    if norm.endswith(_PARTIES):
        return Kind.FULL_NAME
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


def _replace_spans(
    text: str, spans: list[tuple[int, int]], replacement: str
) -> str:
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _replace_phones(text: str, replacement: str) -> str:
    """``text`` with every phone number in it replaced (``phone_spans``).

    A UUID is left whole: its digit groups can form a valid number, and a
    changed one would no longer name the order or cart it stands for.
    """
    parts: list[str] = []
    cursor = 0
    for match in UUID_RE.finditer(text):
        between = text[cursor : match.start()]
        parts.append(_replace_spans(between, phone_spans(between), replacement))
        parts.append(match.group())
        cursor = match.end()
    rest = text[cursor:]
    parts.append(_replace_spans(rest, phone_spans(rest), replacement))
    return "".join(parts)


def _twin(bearer: str) -> str:
    """The staging twin of a bearer value found in a text."""
    try:
        twin = fakes.remap_uuid(UUID(bearer))
    except ValueError:
        return fakes.remap_code(bearer)
    return str(twin) if "-" in bearer else twin.hex


def redact_bearers(text: str, originals: Canaries) -> str:
    """``text`` with every replaced bearer value as its staging twin, and
    nothing else touched: a reference keeps naming the same record."""
    for start, end in reversed(originals.token_spans(text)):
        text = f"{text[:start]}{_twin(text[start:end])}{text[end:]}"
    return text


def redact_text(
    text: str, subject: Any, originals: Canaries, known: Known = ()
) -> str:
    """``text`` with every personal value in it replaced: the row's known
    ones, any e-mail or phone, and every original the run replaced."""
    for original, fake in sorted(known, key=lambda p: -len(p[0])):
        if original:
            text = re.sub(re.escape(original), fake, text, flags=re.IGNORECASE)
    text = EMAIL_RE.sub(lambda m: fakes.email_for(m.group()), text)
    text = redact_bearers(text, originals)
    text = _replace_phones(text, subject.person.phone)
    # One customer's number that is not a valid one, and values only the
    # whole run knows: another person's name, an IP address.
    text = _replace_spans(
        text, originals.replaced_phone_spans(text), subject.person.phone
    )
    text = _replace_spans(text, originals.ip_spans(text), fakes.FAKE_IP)
    return _replace_spans(
        text, originals.name_spans(text), subject.person.full_name
    )


def redact_json(
    value: Any, subject: Any, originals: Canaries, known: Known = ()
) -> Any:
    """``value`` with personal keys replaced and every string rewritten."""
    if isinstance(value, dict):
        return {
            key: _redact_member(key, item, subject, originals, known)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_json(item, subject, originals, known) for item in value]
    if isinstance(value, str):
        return redact_text(value, subject, originals, known)
    if _may_be_phone(value):
        text = str(value)
        redacted = redact_text(text, subject, originals, known)
        return value if redacted == text else redacted
    return value


def _may_be_phone(value: Any) -> bool:
    """A JSON number written as a phone's digits (a bool is an ``int`` too,
    and a negative or a float is never one). The fake that replaces it is a
    string, as for a number under a phone key (``+30…``: not an integer)."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
        and len(str(value)) in _PHONE_DIGITS
    )


def _redact_member(
    key: Any, item: Any, subject: Any, originals: Canaries, known: Known
) -> Any:
    kind = key_kind(str(key))
    if kind is None or item in (None, "", [], {}):
        return redact_json(item, subject, originals, known)
    if isinstance(item, dict | list):
        return redact_json(item, subject, originals, known)
    if isinstance(item, bool):
        return item
    if kind is Kind.UUID:
        return str(fakes.remap_uuid(item))
    if kind is Kind.CODE:
        return fakes.remap_code(item)
    if isinstance(item, int | float) and kind is not Kind.PHONE:
        return redact_json(item, subject, originals, known)
    return _fake_for(kind, subject)
