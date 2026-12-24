"""Postal-address rules shared by every address write path.

The postcode format is data, not code: ``Country.postal_code_pattern``
holds Google's Address Data Service ``zip`` regex for the country, and
the storefront applies the same row's pattern inline at checkout
(``shared/utils/postalCode.ts``). Both sides normalise the same way
before matching, so a postcode one accepts the other accepts too.

Callers:

- ``OrderCreateFromCartSerializer`` / ``OrderWriteSerializer``
- ``UserAddressWriteSerializer``
- ``Order.clean()`` / ``UserAddress.clean()`` (admin edits)
- the ACS voucher builder, which refuses to send a postcode that does
  not match instead of blanking it.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ErrorDetail
lazy from django_stubs_ext import StrOrPromise

lazy from country.models import Country
lazy from region.models import Region

_WHITESPACE_RUN = re.compile(r"\s+")

#: What the storefront stores as the number of a street that has none (its
#: ``NO_STREET_NUMBER``, ``app/utils/streetNumber.ts``): a home delivery
#: refuses a blank number, and the courier's voucher prints the field.
NO_STREET_NUMBER = "χωρίς αριθμό"

# A street number this long that also parses as the country's postcode
# is a postcode typed into the wrong field (prod order #316: "70300").
# Four, not five: Cyprus postcodes are four digits.
_MIN_POSTCODE_LOOKALIKE_LENGTH = 4

# One street line that ends in its number, the way Greek and Cypriot
# addresses are written: "Ερμού 12", "Κηφισίας 123Α", "Ερμού, 12",
# "Ermou 12-14", "Ermou 12/3". The number is ASCII digits (the postcode
# guard reads ASCII alone, like the storefront), at most one letter after
# them, and an optional second number after a dash or a slash.
_LETTER = r"[^\W\d_]"
# The letter may be written apart ("Ερμού 12 Α").
# Never four digits: a long number is a year in a name ("Πλατεία 1821") or a
# postcode.
_ONE_NUMBER = rf"[0-9]{{1,3}}(?: ?{_LETTER}(?!{_LETTER}))?"
_HOUSE_NUMBER = rf"{_ONE_NUMBER}(?:[-/]{_ONE_NUMBER})?"
_STREET_LINE = re.compile(rf"(?P<street>.+?)[ ,]+(?P<number>{_HOUSE_NUMBER})")
# A range or a slash written with spaces is one number when it ends the line:
# "12 - 14".
_SPACED_RANGE = re.compile(r"(?<=[0-9])\s*([-/])\s*(?=[0-9]+(?: ?[^\W\d_])?$)")
# Dashes keyboards and phones type for "-" in a range ("12–14").
_DASHES = str.maketrans(
    {"‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-"}
)
# A street holds a number only as a part of its name (``_is_in_name``). Any
# other number in it ("Ερμού 12, όροφος 3", "Ερμού 12ος 3", "12 Main St")
# means the line cannot be split without guessing which number is the
# house's. The storefront reads a line by the same rules
# (``app/utils/streetNumber.ts``).
_DAY = re.compile(r"(?:[1-9]|[12][0-9]|3[01])[α-ω]*")
# "Πλατεία 1821".
_YEAR = re.compile(r"(?:1[4-9]|20)[0-9]{2}(?:-[0-9]{2,4})?")
# "2ας Μεραρχίας", "5ου Συντάγματος": a genitive is a name's, a floor is
# "2ος". As ``_folded`` writes them.
_GENITIVE_ORDINAL = re.compile(r"[0-9]{1,3}(?:ησ|ασ|ου|ων)")
# "62 Μαρτύρων", "40 Εκκλησιών": a count of what the name is of.
_COUNT = re.compile(r"[0-9]{1,3}")
_PLURAL_GENITIVE_ENDING = "ων"
# A kind of street: the number right after it can start its name.
STREET_KINDS = (
    "οδος",
    "λεωφορος",
    "λεωφ",
    "λ",
    "πλατεια",
    "πλ",
    "παροδος",
    "εο",
    "odos",
    "leoforos",
    "leof",
    "plateia",
    "platia",
    "pl",
    "parodos",
    "eo",
)
# What else an address line counts ("χλμ. 12", "Τ.Θ. 40", "PO Box 40"): the
# number right after it is its own, never the house's. The last ones name a
# flat, a gate or a shop, though a street's name can hold them ("Ap. Pavlou").
COUNTED_WORDS = (
    "τομεας",
    "τετραγωνο",
    "οτ",
    "χλμ",
    "χιλιομετρο",
    "τθ",
    "θυριδα",
    "τκ",
    "στρατοπεδο",
    "tomeas",
    "tetragono",
    "ot",
    "xlm",
    "hlm",
    "km",
    "box",
    "pobox",
    "po-box",
    "tk",
    "highway",
    "route",
    "stratopedo",
    "ap",
    "or",
    "κατ",
    "πυλη",
    "σκαλα",
    "κλιμακιο",
    "μαγαζι",
    "μπλοκ",
)
# Streets whose whole name ends in a kind of street: the number after one is
# the house's ("Ιερά Οδός 265").
STREETS_NAMED_WITH_A_KIND = ("ιερα οδος", "iera odos")
# The months of a date in a street's name, the demotic ones included ("17
# Νοέμβρη").
MONTHS_GENITIVE = (
    "ιανουαριου",
    "φεβρουαριου",
    "μαρτιου",
    "απριλιου",
    "μαιου",
    "ιουνιου",
    "ιουλιου",
    "αυγουστου",
    "σεπτεμβριου",
    "οκτωβριου",
    "νοεμβριου",
    "δεκεμβριου",
    "γεναρη",
    "φλεβαρη",
    "μαρτη",
    "απριλη",
    "μαη",
    "ιουνη",
    "ιουλη",
    "σεπτεμβρη",
    "οκτωβρη",
    "νοεμβρη",
    "δεκεμβρη",
)
# Words that name a floor or a flat, not the street: a number after one is
# the floor's or the flat's, never the house's ("Ερμού, όροφος 3"), so a
# street holding one is never split. Compared without accents, case or a
# final dot.
UNIT_MARKERS = (
    "οροφος",
    "οροφ",
    "ορ",
    "ισογειο",
    "διαμερισμα",
    "διαμ",
    "ημιοροφος",
    "ημιωροφος",
    "υπογειο",
    "κτιριο",
    "κτηριο",
    "κτ",
    "εισοδος",
    "πορτα",
    "κουδουνι",
    "κουδ",
    "γραφειο",
    "γραφ",
    "καταστημα",
    "orofos",
    "orof",
    "imiorofos",
    "isogeio",
    "ypogeio",
    "diamerisma",
    "diam",
    "ktirio",
    "kt",
    "eisodos",
    "porta",
    "koudouni",
    "koud",
    "grafeio",
    "graf",
    "katastima",
    "floor",
    "fl",
    "apt",
    "apartment",
    "unit",
    "suite",
    "flat",
    "building",
    "block",
    "office",
    "door",
    "bell",
)
# Words that only say "number" before the house number ("Ερμού αρ. 12",
# "Ermou No 12"): dropped from the street, whose number they announce.
NUMBER_MARKERS = ("αρ", "αριθ", "αριθμος", "νο", "no", "nr")


def _folded(word: str) -> str:
    """*word* compared as the word lists are written: no accents or
    diaeresis, case-folded, no dots."""
    decomposed = unicodedata.normalize("NFD", word)
    bare = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return bare.casefold().replace(".", "")


# The lists as ``_folded`` compares them (its casefold turns a final "ς"
# into "σ", so the lists are folded the same way, once).
_UNIT_MARKERS = frozenset(map(_folded, UNIT_MARKERS))
_NUMBER_MARKERS = frozenset(map(_folded, NUMBER_MARKERS))
_MONTHS_GENITIVE = frozenset(map(_folded, MONTHS_GENITIVE))
_STREET_KINDS = frozenset(map(_folded, STREET_KINDS))
# A street's name does not end in one of these, unless it is one of the names
# that do.
_BEFORE_ANOTHER_NUMBER = _STREET_KINDS | frozenset(map(_folded, COUNTED_WORDS))
_STREETS_NAMED_WITH_A_KIND = tuple(
    [_folded(word) for word in name.split()]
    for name in STREETS_NAMED_WITH_A_KIND
)


def _normalised_line(line: str) -> str:
    """*line* in the one form it is split in: NFC (a decomposed accent is
    one letter, as the database stores it), every Unicode space a plain
    space and runs of them one, typographic dashes "-", and a range
    written with spaces one number."""
    text = unicodedata.normalize("NFC", line).translate(_DASHES)
    text = "".join(" " if c.isspace() else c for c in text)
    text = _WHITESPACE_RUN.sub(" ", text).strip()
    return _SPACED_RANGE.sub(r"\1", text)


def normalize_postcode(value: str) -> str:
    """Return the canonical form: trimmed, upper-case, single spaces.

    Internal whitespace is collapsed rather than removed because some
    of Google's patterns require the space (``FIQQ 1ZZ``, ``LIMA 23``);
    the patterns that allow it make it optional (``\\d{3} ?\\d{2}``), so
    both ``70300`` and ``703 00`` stay valid Greek postcodes.
    """
    return _WHITESPACE_RUN.sub(" ", value).strip().upper()


@lru_cache(maxsize=256)
def _compiled(pattern: str) -> re.Pattern[str]:
    # ASCII, like the storefront's (flag-less) JavaScript RegExp: ``\d``
    # must not accept non-ASCII digits one side would reject.
    return re.compile(pattern, re.ASCII)


def postcode_matches(country: Country, value: str) -> bool:
    """True when ``value`` is a valid postcode for ``country``.

    An empty value never matches. A country without a pattern accepts
    any non-empty value: there is no format to check against.
    """
    postcode = normalize_postcode(value)
    if not postcode:
        return False
    pattern = country.postal_code_pattern
    if not pattern:
        return True
    return _compiled(pattern).fullmatch(postcode) is not None


def _coded(code: str, message: StrOrPromise) -> ErrorDetail:
    """A message that keeps its stable code through ``ValidationError``.

    The rules below serve a DRF serializer and a model ``clean()`` alike;
    DRF reads ``ErrorDetail.code`` where Django just sees a ``str``.
    """
    return ErrorDetail(str(message), code)


def split_street_line(line: str) -> tuple[str, str] | None:
    """The street and its number from one line whose number follows the
    street, or ``None`` when it cannot be split without guessing. The one
    place Django splits a street line: a caller that sends one line
    instead of a street and a number gets the same two columns the courier
    voucher reads.

    A wrong number sends the parcel elsewhere, which is worse than asking
    for the number again (``street_number_missing``), so the rules are
    explicit:

    1. The line is normalised first (``_normalised_line``).
    2. It ends in the house number (``_STREET_LINE``), of one to three
       digits: "Ηρώων 1940" and "Εγνατίας 54622" end in none. A number
       written first ("12 Main St") is never read.
    3. A comma or a semicolon in the street is allowed only as a comma
       directly before the number ("Ερμού, 12"); one anywhere else ("Ερμού
       12, όροφος 3", "Εγνατίας 12, 546 22") refuses the line.
    4. A floor or flat word (``UNIT_MARKERS``) in the street refuses it:
       the number after it is not the house's ("Ερμού, όροφος 3").
    5. A word that only says "number" before it (``NUMBER_MARKERS``) is
       dropped from the street ("Ερμού αρ. 12" -> "Ερμού", "12"). What is
       left does not end in a kind of street or in a word that counts
       something else (``_counts_what_follows``): "Οδός 25" is a street's
       name, "Τ.Θ. 40" a post-office box. "Ιερά Οδός 265" is a house number
       (``STREETS_NAMED_WITH_A_KIND``).
    6. The street holds no number but one that is a part of its name
       (``_is_in_name``): "28η Οκτωβρίου 15", "Οδός 1ης Μαΐου 3",
       "Λεωφόρος 62 Μαρτύρων 100", "2ας Μεραρχίας 14", "Πλατεία 1821 5".
    7. The street ends in a letter, in an abbreviation's dot after one
       ("Main St. 12") or in a year ("Πλατεία 1821 5").

    The street is returned in its normalised form.
    """
    match = _STREET_LINE.fullmatch(_normalised_line(line))
    if match is None:
        return None
    street = match["street"].rstrip(" ,")
    if "," in street or ";" in street:
        return None
    words = street.split()
    folded = [_folded(word) for word in words]
    if any(word in _UNIT_MARKERS for word in folded):
        return None
    while folded and folded[-1] in _NUMBER_MARKERS:
        words.pop()
        folded.pop()
    if folded and _counts_what_follows(folded):
        return None
    if not all(
        _is_in_name(folded, index)
        for index, word in enumerate(words)
        if any(char.isdigit() for char in word)
    ):
        return None
    street = " ".join(words)
    if not any(char.isalpha() for char in street):
        return None
    last = street.rstrip(".")[-1:]
    if not (last.isalpha() or (words and _YEAR.fullmatch(words[-1]))):
        return None
    number = match["number"]
    # ``[^\W\d_]`` also admits a character that is alphanumeric without
    # being a digit, such as a superscript "²": the suffix must be a letter.
    if not all(
        char.isalpha() for char in number if char not in "0123456789-/ "
    ):
        return None
    return street, number


def _counts_what_follows(folded: list[str]) -> bool:
    """Whether a street's words end so that the number after them is not the
    house's: in a kind of street ("Οδός 25"), or in a word that counts
    something else, its letters written apart included ("Τ. Θ. 40")."""
    if any(folded[-len(name) :] == name for name in _STREETS_NAMED_WITH_A_KIND):
        return False
    letters = 0
    while letters < len(folded) and len(folded[-1 - letters]) == 1:
        letters += 1
    last = "".join(folded[-letters:]) if letters > 1 else folded[-1]
    return last in _BEFORE_ANOTHER_NUMBER


def _is_in_name(folded: list[str], index: int) -> bool:
    """Whether the number at *index* of a street's words is a part of its
    name, by what stands around it: a year anywhere but at the start, the
    day of a date (before a month), and, at the start of the name or right
    after a kind of street, a genitive ordinal or a count before a genitive
    plural."""
    word = folded[index]
    if index > 0 and _YEAR.fullmatch(word):
        return True
    if index + 1 == len(folded):
        return False
    following = folded[index + 1]
    if _DAY.fullmatch(word) and following in _MONTHS_GENITIVE:
        return True
    opens_name = index == 0 or folded[index - 1] in _STREET_KINDS
    return opens_name and bool(
        _GENITIVE_ORDINAL.fullmatch(word)
        or (
            _COUNT.fullmatch(word)
            and following.endswith(_PLURAL_GENITIVE_ENDING)
        )
    )


def customer_street_line(street: str, street_number: str) -> str:
    """A street and its number as a customer reads them.

    A street without a number is its name alone: the words stored for it
    (:data:`NO_STREET_NUMBER`) are for the courier and the store.
    """
    if street_number.strip() == NO_STREET_NUMBER:
        street_number = ""
    return f"{street} {street_number}".strip()


def street_number_missing() -> ErrorDetail:
    """The error of a street line sent without a street number when no
    number can be split from it (``split_street_line``)."""
    return _coded(
        "street_number_missing",
        _(
            "Add the street number after the street name, for example "
            "Ermou 12, or enter it in the street number field."
        ),
    )


def postcode_error(country: Country) -> StrOrPromise:
    """The shopper-facing message for a postcode ``country`` rejects."""
    if country.postal_code_example:
        return _("Enter a valid postcode, e.g. %(example)s.") % {
            "example": country.postal_code_example
        }
    return _("Enter a valid postcode.")


def address_errors(
    *,
    country: Country,
    street: str,
    street_number: str,
    zipcode: str,
    region: Region | None = None,
) -> dict[str, list[StrOrPromise]]:
    """Field errors for a delivery address, keyed by model field name.

    Five rules, the first three aimed at the mix-up that let order #316
    through (street "1", street number "70300", a non-numeric postcode):

    - the postcode matches the country's format;
    - the street name contains a letter, so a bare number is rejected;
    - the street number is not itself a postcode of that country;
    - a region is required exactly when the country has any — added
      for the full ISO 3166-1 seed, most of which have none, so a
      region can no longer be unconditionally required at the field
      level (``UserAddressWriteSerializer.region`` is
      ``required=False``; this validator is what actually enforces
      it, per-country);
    - the region, when given, actually belongs to the country — added
      for Cyprus, where a Greek region picked by a stale client would
      otherwise pair silently with a Cypriot address (this also covers
      "a region was given for a country that has none": no region row
      can belong to a country with zero of them).
    """
    errors: dict[str, list[StrOrPromise]] = {}

    if not postcode_matches(country, zipcode):
        errors["zipcode"] = [
            _coded("invalid_postcode", postcode_error(country))
        ]

    if street and not any(char.isalpha() for char in street):
        errors["street"] = [
            _coded(
                "street_name_missing",
                _(
                    "Enter the street name here; the number goes in the "
                    "street number field."
                ),
            )
        ]

    number = normalize_postcode(street_number)
    if (
        country.postal_code_pattern
        and len(number.replace(" ", "")) >= _MIN_POSTCODE_LOOKALIKE_LENGTH
        and postcode_matches(country, number)
    ):
        errors["street_number"] = [
            _coded(
                "street_number_is_postcode",
                _(
                    "This looks like a postcode. Enter the street number "
                    "here and the postcode in the postcode field."
                ),
            )
        ]

    if region is None:
        if country.regions.exists():
            errors["region"] = [
                _coded(
                    "region_required",
                    _("Select a region for the selected country."),
                )
            ]
    elif region.country_id != country.alpha_2:
        errors["region"] = [
            _coded(
                "region_country_mismatch",
                _("Select a region that belongs to the selected country."),
            )
        ]

    return errors


def region_errors(
    country_code: str | None, region_code: str | None
) -> dict[str, list[StrOrPromise]]:
    """The error of a ``region_id`` a request body sent, keyed by that
    field: none sent, or one that exists and belongs to the country, is
    no error. The request-side check the order and the quote share, so an
    unknown region is a field error, never a foreign key the database
    refuses."""
    if not region_code:
        return {}
    region = Region.objects.filter(alpha=region_code).first()
    if region is None:
        return {
            "region_id": [_coded("region_invalid", _("Select a valid region."))]
        }
    if country_code and region.country_id != country_code.upper():
        return {
            "region_id": [
                _coded(
                    "region_country_mismatch",
                    _("Select a region that belongs to the selected country."),
                )
            ]
        }
    return {}


ADDRESS_FIELDS = ("country", "region", "street", "street_number", "zipcode")


def address_update_errors(
    attrs: dict[str, Any], instance: object | None
) -> dict[str, list[StrOrPromise]]:
    """Serializer-side rules for an address write over a stored row.

    ``attrs`` (validated serializer data) is merged over ``instance``.
    The address is judged only when that changes it, so a write that
    leaves the address alone does not re-judge one that predates the
    rules. On success the postcode in ``attrs`` is normalised in place.
    """
    stored = (
        {field: getattr(instance, field) for field in ADDRESS_FIELDS}
        if instance is not None
        else {}
    )
    address = {
        field: attrs.get(field, stored.get(field)) for field in ADDRESS_FIELDS
    }
    changed = any(
        field not in stored or address[field] != stored[field]
        for field in ADDRESS_FIELDS
    )
    if not changed or address["country"] is None:
        return {}
    errors = address_errors(
        country=address["country"],
        street=address["street"],
        street_number=address["street_number"],
        zipcode=address["zipcode"],
        region=address["region"],
    )
    if not errors:
        attrs["zipcode"] = normalize_postcode(address["zipcode"])
    return errors


def model_address_errors(instance: Any) -> dict[str, list[StrOrPromise]]:
    """``Model.clean()``-side rules for an ``Order`` / ``UserAddress``.

    Judged only when the address differs from the stored row (or there
    is none yet), so an admin saving an old record for an unrelated
    reason is not blocked by an address that predates the rules. On
    success the instance's postcode is normalised in place.
    """
    if instance.country_id is None:
        return {}
    fields = ("country_id", "region_id", "street", "street_number", "zipcode")
    stored = (
        type(instance)
        ._base_manager.filter(pk=instance.pk)
        .values(*fields)
        .first()
        if instance.pk
        else None
    )
    if stored is not None and all(
        getattr(instance, field) == stored[field] for field in fields
    ):
        return {}
    errors = address_errors(
        country=instance.country,
        street=instance.street,
        street_number=instance.street_number,
        zipcode=instance.zipcode,
        region=instance.region,
    )
    if not errors:
        instance.zipcode = normalize_postcode(instance.zipcode)
    return errors


# The stored pattern also runs in the storefront, as a JavaScript RegExp
# without the ``u`` flag (``shared/utils/postalCode.ts``). Python accepts
# syntax JavaScript rejects (named ``(?P<…>)`` groups, inline flags) or
# reads differently (``\A``/``\Z`` as letters, ``{,3}`` and an unclosed
# ``{`` as text, ``[]`` as an empty class), and then the two sides
# disagree on what a postcode is. So the pattern may use only this
# subset, which both engines read alike.
_ESCAPES = frozenset("dDsSwWbB") | frozenset("\\.^$|?*+()[]{}-/")
_CLASS_ESCAPES = frozenset("dDsSwW") | frozenset("\\]^[-./")
_GROUP_OPENERS = ("(?:", "(?=", "(?!", "(?<=", "(?<!")
_BOUNDS = re.compile(r"\{(\d+)(?:(,)(\d*))?\}")


def _class_end(pattern: str, start: int) -> int | None:
    """The index after the ``[...]`` class opening at ``start``, or None
    when it holds a construct the engines read differently."""
    i = start + 1
    if i < len(pattern) and pattern[i] == "^":
        i += 1
    if i < len(pattern) and pattern[i] == "]":
        return None  # ``[]`` is empty in JavaScript, a literal ``]`` in Python
    while i < len(pattern):
        char = pattern[i]
        if char == "]":
            return i + 1
        if char == "[":
            return None  # POSIX classes, nested sets
        if char == "\\":
            if i + 1 >= len(pattern) or pattern[i + 1] not in _CLASS_ESCAPES:
                return None
            i += 2
            continue
        i += 1
    return None


def non_portable_construct(pattern: str) -> str | None:
    """The first construct of ``pattern`` that Python's ``re`` and the
    storefront's JavaScript ``RegExp`` do not read alike, or None."""
    i, length = 0, len(pattern)
    repeatable = False
    while i < length:
        char = pattern[i]
        if char == "\\":
            escaped = pattern[i + 1 : i + 2]
            # A one-digit backreference, \1–\9; one to a missing group
            # fails to compile below. Longer ones are octal in JavaScript.
            next_is_digit = pattern[i + 2 : i + 3].isdigit()
            if escaped and escaped in "123456789" and not next_is_digit:
                i, repeatable = i + 2, True
                continue
            if not escaped or escaped not in _ESCAPES:
                return pattern[i : i + 2]
            i, repeatable = i + 2, escaped not in "bB"
        elif char == "[":
            end = _class_end(pattern, i)
            if end is None:
                return pattern[i:]
            i, repeatable = end, True
        elif char == "(":
            if pattern.startswith("(?", i):
                openers = (
                    o for o in _GROUP_OPENERS if pattern.startswith(o, i)
                )
                opener = next(openers, None)
                if opener is None:
                    return pattern[i : i + 3]
                i += len(opener)
            else:
                i += 1
            repeatable = False
        elif char in "*+?":
            if not repeatable:
                # Nothing to repeat, or a second quantifier: possessive.
                return pattern[max(i - 1, 0) : i + 1]
            i += 2 if pattern[i + 1 : i + 2] == "?" else 1
            repeatable = False
        elif char == "{":
            bounds = _BOUNDS.match(pattern, i)
            if not repeatable or bounds is None:
                return pattern[i : i + 4]
            low, comma, high = bounds.groups()
            if comma and high and int(high) < int(low):
                return bounds.group()
            i = bounds.end()
            i += 1 if pattern[i : i + 1] == "?" else 0
            repeatable = False
        else:
            # ``)``, ``.`` and literals can be repeated; ``^``, ``$`` and ``|`` cannot.
            repeatable = char not in "^$|"
            i += 1
    return None


def validate_postal_code_pattern(value: str) -> None:
    """Model validator: the stored pattern must compile, with the flags
    matching uses, and use only syntax the storefront reads the same way."""
    construct = non_portable_construct(value)
    if construct is not None:
        raise ValidationError(
            _(
                "Use only regular-expression syntax the storefront reads "
                "the same way: “%(construct)s” is not supported."
            ),
            params={"construct": construct},
        )
    try:
        re.compile(value, re.ASCII)
    except re.error as exc:
        raise ValidationError(
            _("Enter a valid regular expression: %(error)s"),
            params={"error": str(exc)},
        ) from exc
