"""``core.utils.ids.parse_id``: the one place text becomes a record id."""

from __future__ import annotations

import pytest

from core.utils.ids import MAX_ID, parse_count, parse_id


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1", 1), ("0042", 42), (str(MAX_ID), MAX_ID)],
)
def test_digits_spell_the_id(text, expected):
    assert parse_id(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "0",
        "-4",
        "4.5",
        " 4",
        "٤",
        "weekly",
        str(MAX_ID + 1),
        "9" * 5000,
    ],
    ids=[
        "empty",
        "zero",
        "negative",
        "decimal",
        "space",
        "non-ascii digit",
        "word",
        "past a bigint",
        "past the conversion limit",
    ],
)
def test_anything_else_is_no_id(text):
    assert parse_id(text) is None


def test_zero_is_a_count_and_no_id():
    assert parse_count("0") == 0
    assert parse_id("0") is None


@pytest.mark.parametrize(
    "text", ["", "-1", "1.5", "٤", str(MAX_ID + 1), "9" * 5000]
)
def test_a_count_refuses_what_is_no_whole_number_a_bigint_holds(text):
    assert parse_count(text) is None
