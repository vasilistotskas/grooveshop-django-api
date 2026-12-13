"""``core.utils.sizes.parse_size``: a size read from a header."""

from __future__ import annotations

import pytest

from core.utils.ids import MAX_ID
from core.utils.sizes import parse_size


@pytest.mark.parametrize(
    ("text", "expected"),
    [("0", 0), ("10", 10), ("0042", 42), (str(MAX_ID), MAX_ID)],
)
def test_digits_spell_the_size(text, expected):
    assert parse_size(text) == expected


@pytest.mark.parametrize(
    "text",
    [str(MAX_ID + 1), "9" * 5000, "0" * 5000 + "9" * 30],
    ids=["past a bigint", "past the conversion limit", "leading zeros"],
)
def test_a_size_past_any_limit_is_the_largest_size(text):
    assert parse_size(text) == MAX_ID


def test_leading_zeros_do_not_make_a_small_size_large():
    assert parse_size("0" * 5000 + "7") == 7


@pytest.mark.parametrize("text", ["", "-1", "1.5", " 4", "٤", "abc"])
def test_anything_else_is_no_size(text):
    assert parse_size(text) is None
