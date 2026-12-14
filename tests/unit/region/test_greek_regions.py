"""``region.data.greece``: the 14 ISO 3166-2:GR regions and the postcode
match rule over their prefixes."""

from __future__ import annotations

import pytest

from region.data.greece import GREEK_REGIONS, region_for_postcode

ISO_CODES = [f"GR-{letter}" for letter in "ABCDEFGHIJKLM"] + ["GR-69"]

#: Postcodes that serve villages of two regions, and the two.
AMBIGUOUS = {
    "25004": {"GR-G", "GR-J"},
    "27061": {"GR-G", "GR-J"},
    "33056": {"GR-G", "GR-H"},
    "35010": {"GR-E", "GR-H"},
    "43150": {"GR-E", "GR-H"},
    "44200": {"GR-D", "GR-E"},
    "47040": {"GR-D", "GR-G"},
}


def test_the_fourteen_iso_regions_each_with_both_names():
    assert sorted(region.code for region in GREEK_REGIONS) == sorted(ISO_CODES)
    assert [region.sort_order for region in GREEK_REGIONS] == list(range(1, 15))
    assert all(region.el and region.en for region in GREEK_REGIONS)


def test_a_five_digit_entry_is_listed_by_two_regions_only_when_ambiguous():
    listed: dict[str, set[str]] = {}
    for region in GREEK_REGIONS:
        for prefix in region.postcode_prefixes:
            listed.setdefault(prefix, set()).add(region.code)

    assert {p: codes for p, codes in listed.items() if len(codes) > 1} == (
        AMBIGUOUS
    )
    assert {len(prefix) for prefix in listed} == {2, 5}
    assert all(prefix.isdigit() for prefix in listed)


@pytest.mark.parametrize(
    ("postcode", "code"),
    [
        ("10679", "GR-I"),
        ("54622", "GR-B"),
        ("546 22", "GR-B"),
        (" 81100 ", "GR-K"),
        ("85100", "GR-L"),
        # Mount Athos's exact codes beat Central Macedonia's "63".
        ("63086", "GR-69"),
        ("63087", "GR-69"),
        ("63088", "GR-B"),
    ],
)
def test_the_longest_entry_names_the_region(postcode, code):
    assert region_for_postcode(postcode) == code


@pytest.mark.parametrize(
    "postcode",
    [
        *AMBIGUOUS,
        # No entry starts with 39, 75 or 99.
        "39000",
        "75000",
        "99999",
        "",
        "5462",
        "546221",
        "GR54622",
        "١٠٦٧٩",
    ],
)
def test_no_region_is_named_for_an_unclear_postcode(postcode):
    assert region_for_postcode(postcode) is None
