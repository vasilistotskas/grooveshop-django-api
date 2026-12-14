"""The Greek regions as ``0014_iso_greek_regions`` knew them: a frozen copy.

A migration must do on every database what it did on the first one, however
the app changes later, so ``0014`` reads this module and not
``region.data.greece``, which the app keeps current (a name, a postcode
entry). Nothing else imports it, and it is never edited: a later change to
the regions is a migration of its own.

Sources, checked against each other with no mismatch: ISO 3166-2:GR
(Wikipedia, Debian iso-codes, CLDR) for the codes and names; Eurostat
GISCO postal code points 2020, 2024 and 2025, the Hellenic Post (ELTA)
branch list and el.wikipedia's postcode list for the postcodes.

Attribution: © European Union - GISCO, 2024, postal code point dataset,
Licence CC-BY-SA 4.0.

The match rule (``region_for_postcode``): strip the spaces, then take the
longest entry the five digits start with, so an exact five-digit entry
beats its two-digit prefix (Mount Athos 63086 and 63087 inside Central
Macedonia's 63). A postcode serving villages of two regions is listed
under each of them, so it matches twice and names no region. A postcode
no entry covers names none either.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: ``0009``'s code -> ISO 3166-2:GR, for every old region but «Αιγαίο».
NEW_CODES = {
    "GR-14": "GR-I",
    "GR-17": "GR-B",
    "GR-6": "GR-E",
    "GR-8": "GR-G",
    "GR-13": "GR-M",
    "GR-10": "GR-J",
    "GR-15": "GR-A",
    "GR-9": "GR-H",
    "GR-5": "GR-D",
    "GR-4": "GR-C",
    "GR-7": "GR-F",
}
#: «Αιγαίο», which became the two Aegean regions below.
MERGED_AEGEAN = "GR-12"
NORTH_AEGEAN = "GR-K"
SOUTH_AEGEAN = "GR-L"
#: Mount Athos had no row in ``0009``: its postcodes were Central
#: Macedonia's (``GR-17``, now ``CENTRAL_MACEDONIA``), so a shipping zone
#: that covered Central Macedonia reached it, and keeps reaching it.
CENTRAL_MACEDONIA = "GR-B"
MOUNT_ATHOS = "GR-69"
OLD_CODES = (*NEW_CODES, MERGED_AEGEAN)


@dataclass(frozen=True)
class GreekRegion:
    code: str
    sort_order: int
    el: str
    en: str
    postcode_prefixes: tuple[str, ...]

GREEK_REGIONS: tuple[GreekRegion, ...] = (
    GreekRegion(
        code="GR-I",
        sort_order=1,
        el="Αττική",
        en="Attica",
        postcode_prefixes=(
            "10",
            "11",
            "12",
            "13",
            "14",
            "15",
            "16",
            "17",
            "18",
            "19",
            "80",
        ),
    ),
    GreekRegion(
        code="GR-B",
        sort_order=2,
        el="Κεντρική Μακεδονία",
        en="Central Macedonia",
        postcode_prefixes=(
            "54",
            "55",
            "56",
            "57",
            "58",
            "59",
            "60",
            "61",
            "62",
            "63",
        ),
    ),
    GreekRegion(
        code="GR-E",
        sort_order=3,
        el="Θεσσαλία",
        en="Thessaly",
        postcode_prefixes=(
            "35010",
            "37",
            "38",
            "40",
            "41",
            "42",
            "43",
            "43150",
            "44200",
        ),
    ),
    GreekRegion(
        code="GR-G",
        sort_order=4,
        el="Δυτική Ελλάδα",
        en="West Greece",
        postcode_prefixes=(
            "25",
            "25004",
            "26",
            "27",
            "27061",
            "30",
            "33056",
            "47040",
        ),
    ),
    GreekRegion(
        code="GR-M",
        sort_order=5,
        el="Κρήτη",
        en="Crete",
        postcode_prefixes=(
            "70",
            "71",
            "72",
            "73",
            "74",
        ),
    ),
    GreekRegion(
        code="GR-J",
        sort_order=6,
        el="Πελοπόννησος",
        en="Peloponnese",
        postcode_prefixes=(
            "20",
            "21",
            "22",
            "23",
            "24",
            "25004",
            "27061",
        ),
    ),
    GreekRegion(
        code="GR-A",
        sort_order=7,
        el="Ανατολική Μακεδονία και Θράκη",
        en="East Macedonia and Thrace",
        postcode_prefixes=(
            "64",
            "65",
            "66",
            "67",
            "68",
            "69",
        ),
    ),
    GreekRegion(
        code="GR-H",
        sort_order=8,
        el="Στερεά Ελλάδα",
        en="Central Greece",
        postcode_prefixes=(
            "32",
            "33",
            "33056",
            "34",
            "35",
            "35010",
            "36",
            "43150",
        ),
    ),
    GreekRegion(
        code="GR-D",
        sort_order=9,
        el="Ήπειρος",
        en="Epirus",
        postcode_prefixes=(
            "44",
            "44200",
            "45",
            "46",
            "47",
            "47040",
            "48",
        ),
    ),
    GreekRegion(
        code="GR-C",
        sort_order=10,
        el="Δυτική Μακεδονία",
        en="West Macedonia",
        postcode_prefixes=(
            "50",
            "51",
            "52",
            "53",
        ),
    ),
    GreekRegion(
        code="GR-F",
        sort_order=11,
        el="Ιόνια Νησιά",
        en="Ionian Islands",
        postcode_prefixes=(
            "28",
            "29",
            "31",
            "49",
        ),
    ),
    GreekRegion(
        code="GR-K",
        sort_order=12,
        el="Βόρειο Αιγαίο",
        en="North Aegean",
        postcode_prefixes=(
            "81",
            "82",
            "83",
        ),
    ),
    GreekRegion(
        code="GR-L",
        sort_order=13,
        el="Νότιο Αιγαίο",
        en="South Aegean",
        postcode_prefixes=(
            "84",
            "85",
        ),
    ),
    GreekRegion(
        code="GR-69",
        sort_order=14,
        el="Άγιον Όρος",
        en="Mount Athos",
        postcode_prefixes=(
            "63086",
            "63087",
        ),
    ),
)

_POSTCODE = re.compile(r"[0-9]{5}")


def region_for_postcode(postcode: str) -> str | None:
    """The one region a Greek ``postcode`` is in; ``None`` when it is not
    five digits, no entry covers it, or two regions share its longest
    match."""
    digits = "".join(postcode.split())
    if not _POSTCODE.fullmatch(digits):
        return None
    matches = [
        (len(prefix), region.code)
        for region in GREEK_REGIONS
        for prefix in region.postcode_prefixes
        if digits.startswith(prefix)
    ]
    longest = max((length for length, _ in matches), default=0)
    codes = [code for length, code in matches if length == longest]
    return codes[0] if len(codes) == 1 else None
