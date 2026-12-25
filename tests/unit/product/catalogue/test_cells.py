"""Every kind of cell gives back the value it was written from."""

from __future__ import annotations

import random
import time
from decimal import Decimal

import pytest

from admin.export import csv_cell
from product.catalogue import cells
from product.catalogue.cells import CellError, Ref
from product.catalogue.files import csv_text, read_csv_text


@pytest.mark.parametrize(
    ("kind", "value", "cell"),
    [
        (cells.CODE, "00123", "00123"),
        (cells.TEXT, 'Κούπα "Α"; 5€\nμπλε', 'Κούπα "Α"; 5€\nμπλε'),
        (cells.TEXT, "=1+1", "=1+1"),
        (cells.TEXT, "", None),
        (cells.MONEY, Decimal("12.50"), Decimal("12.5")),
        (cells.MONEY, Decimal("1000.00"), Decimal(1000)),
        (cells.MONEY, None, None),
        (cells.WHOLE, 0, 0),
        (cells.FLAG, True, 1),
        (cells.FLAG, False, 0),
        (cells.NAME_OR_NUMBER, Ref(12), "#12"),
        (cells.NAME_OR_NUMBER, "#12", r"\#12"),
        (cells.NAME_OR_NUMBER, r"\#12", r"\\#12"),
        (cells.NAME_OR_NUMBER, r"A\B | C", r"A\B | C"),
        (cells.NAME_OR_NUMBER, "", None),
        (cells.NAMES, [Ref(7), "#7", "a|b", "#7a"], r"#7 | \#7 | a\|b | #7a"),
        (cells.NAMES, [r"\#7"], r"\\#7"),
        (cells.PATH, [Ref(4)], "#4"),
        (cells.ITEMS, ["#1", "b"], "#1 | b"),
        (cells.PATH, ["Σπίτι", "A>B"], r"Σπίτι > A\>B"),
        (cells.PATH, ["A\\", "B"], "A\\\\ > B"),
        (cells.PATH, [], None),
        (cells.ITEMS, ["a", "", "c|d"], r"a |  | c\|d"),
        (cells.ITEMS, ["", "b"], " | b"),
        (cells.ITEMS, ["a", ""], "a | "),
        (
            cells.ATTRIBUTES,
            [("Χρώμα", ["Κόκκινο", "Μπλε"]), ("Μέγεθος", ["M"])],
            "Χρώμα: Κόκκινο | Μπλε; Μέγεθος: M",
        ),
        (
            cells.ATTRIBUTES,
            [("a:b;c", ["1|2", "\\"])],
            r"a\:b\;c: 1\|2 | \\",
        ),
        (
            cells.ATTRIBUTES,
            [(Ref(3), [Ref(4), "#4"]), ("Colour", [])],
            r"#3: #4 | \#4; Colour: ",
        ),
        (cells.ATTRIBUTES, [], None),
    ],
)
def test_a_value_is_written_and_read_back(kind, value, cell):
    written = kind.write(value)

    assert written == cell
    assert type(written) is type(cell)
    assert kind.read(written) == value


@pytest.mark.parametrize(
    ("metres_or_kilos", "cell"),
    [(0.07 * 100, "7"), (0.25, "0.25"), (0.0, "0"), (1200.0, "1200")],
)
def test_a_measure_has_no_noise_of_its_float(metres_or_kilos, cell):
    assert str(cells.MEASURE.write(metres_or_kilos)) == cell


def test_a_list_with_nothing_in_it_is_an_empty_cell():
    assert cells.ITEMS.write(["", ""]) is None
    assert cells.ITEMS.read(None) == []


def test_what_no_spreadsheet_keeps_is_written_as_it_comes_back():
    written = cells.TEXT.write("a\r\nb\rc\x0bd\x00")

    assert written == "a\nb\ncd"
    assert cells.TEXT.read(written) == "a\nb\ncd"


@pytest.mark.parametrize(
    ("kind", "cell", "value"),
    [
        (cells.MONEY, "12,5", Decimal("12.5")),
        (cells.MONEY, " 12.5 ", Decimal("12.5")),
        (cells.MONEY, 12.1, Decimal("12.1")),
        (cells.MONEY, "", None),
        (cells.MONEY, "0.250", Decimal("0.25")),
        (cells.MONEY, ",5", Decimal("0.5")),
        (cells.WHOLE, 2000.0, 2000),
        (cells.WHOLE, "2000", 2000),
        (cells.WHOLE, "8,0", 8),
        (cells.WHOLE, 3.0, 3),
        (cells.FLAG, True, True),
        (cells.FLAG, None, None),
        (cells.CODE, 5201234567890, "5201234567890"),
        (cells.CODE, 123.0, "123"),
        (cells.NAME_OR_NUMBER, " #12 ", Ref(12)),
        (cells.NAME_OR_NUMBER, 12, "12"),
        (cells.ATTRIBUTES, "Colour: Red | ; ", [("Colour", ["Red"])]),
        (cells.PATH, "Home>Kitchen", ["Home", "Kitchen"]),
    ],
)
def test_what_a_person_types_is_read(kind, cell, value):
    assert kind.read(cell) == value


@pytest.mark.parametrize(
    ("kind", "cell"),
    [
        (cells.MONEY, "1.234,50"),
        (cells.MONEY, "δώδεκα"),
        (cells.MONEY, "NaN"),
        (cells.MONEY, "12_50"),
        (cells.MONEY, "1,2E+03"),
        (cells.MONEY, "1.250"),
        (cells.MONEY, "1,250"),
        (cells.WHOLE, "2.000"),
        (cells.WHOLE, "2,000"),
        (cells.WHOLE, "1_0"),
        (cells.WHOLE, "2,5"),
        (cells.FLAG, "2"),
        (cells.ATTRIBUTES, ": Red"),
        (cells.ATTRIBUTES, "Χρώμα"),
        (cells.ATTRIBUTES, "a: b: c"),
    ],
)
def test_what_cannot_be_read_is_refused(kind, cell):
    with pytest.raises(CellError):
        kind.read(cell)


class TestCsvText:
    @pytest.mark.parametrize(
        ("text", "cell"),
        [
            ("=1+1", "'=1+1"),
            ("'=1+1", "''=1+1"),
            ("a;=1", "a;'=1"),
            ("a;'=1", "a;''=1"),
            ("+30 210 1234567", "+30 210 1234567"),
            ("it's = fine", "it's = fine"),
        ],
    )
    def test_a_formula_is_marked(self, text, cell):
        assert csv_text(text) == cell
        assert read_csv_text(cell) == text

    def test_a_long_run_of_apostrophes_is_read_once(self):
        # Rescanned from each apostrophe, this takes most of a minute.
        text = "'" * 50_000 + "a"
        started = time.perf_counter()

        assert csv_text(text) == text
        assert read_csv_text(text) == text
        assert time.perf_counter() - started < 5

    def test_any_text_comes_back(self):
        random_ = random.Random(1249)
        for _ in range(50_000):
            text = "".join(
                random_.choices("a1'\";=+-@ \t\n＝", k=random_.randint(0, 9))
            )
            assert read_csv_text(csv_text(text)) == text, repr(text)

    def test_no_text_of_ours_escapes_the_shared_rule(self):
        # Marking an apostrophe of the text's own never unmarks a formula.
        random_ = random.Random(1249)
        for _ in range(20_000):
            text = "".join(
                random_.choices("a'\";=+ \t", k=random_.randint(0, 9))
            )
            assert csv_cell(csv_text(text)) == csv_text(text), repr(text)
