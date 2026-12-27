"""How a heading and a cell of WooCommerce's export are read."""

from __future__ import annotations

import csv
import time
from decimal import Decimal
from pathlib import Path

import pytest

from product.catalogue import adapted
from product.catalogue.reading import KEYS
from product.catalogue.woocommerce import values
from product.catalogue.woocommerce.headings import is_export, read_headings

FILES = Path(__file__).parents[3] / "fixtures" / "woocommerce"


def first_row(language: str) -> list[str]:
    path = FILES / f"{language}.csv"
    with path.open(encoding="utf-8-sig", newline="") as file:
        return [heading.lower() for heading in next(csv.reader(file))]


@pytest.mark.parametrize("language", ["el", "en"])
def test_every_heading_of_a_real_file_is_known(language):
    keys = first_row(language)

    found = read_headings(keys)

    assert is_export(keys)
    assert found.unknown == []
    assert len(found.attributes) == 3
    assert found.units == {
        "weight": Decimal("0.001"),
        "length": Decimal("0.1"),
        "width": Decimal("0.1"),
        "height": Decimal("0.1"),
    }


def test_both_languages_have_the_same_columns():
    greek, english = (read_headings(first_row(each)) for each in ("el", "en"))

    assert greek.places.keys() == english.places.keys()


@pytest.mark.parametrize(
    ("heading", "column", "unit"),
    [
        ("weight (kg)", "weight", "1"),
        ("βάρος (κ.)", "weight", "1"),
        ("βάρος (kg)", "weight", "1"),
        ("weight (lbs)", "weight", "0.45359237"),
        ("weight (oz)", "weight", "0.028349523125"),
        ("μήκος (m)", "length", "100"),
        ("width (in)", "width", "2.54"),
        ("ύψος (yd)", "height", "91.44"),
    ],
)
def test_the_unit_of_a_measure(heading, column, unit):
    assert read_headings([heading]).units == {column: Decimal(unit)}


def test_a_unit_nobody_knows_is_an_unknown_column():
    found = read_headings(["weight (stone)"])

    assert (found.units, found.unknown) == ({}, [0])


def test_a_number_no_attribute_has():
    found = read_headings([f"attribute {'9' * 5_000} name"])

    assert (found.attributes, found.unknown) == ([], [0])


def test_the_columns_that_other_plugins_add():
    found = read_headings(["id", "meta: _seo", "download 1 url", "wholesale"])

    assert (found.meta, found.unknown) == ([1], [3])


@pytest.mark.parametrize(
    "keys",
    [
        sorted(KEYS),
        ["sku", "stock", "tags", "images"],
        # A supplier's own list.
        ["id", "type", "sku", "name", "categories", "stock"],
        # Without its type a variation looks like a product.
        ["id", "sku", "published", "tax class", "regular price"],
        ["type", "published", "tax class", "regular price"],
    ],
)
def test_what_is_no_export_of_woocommerce(keys):
    assert not is_export(keys)


@pytest.mark.parametrize(
    ("cell", "read"),
    [
        ("'=POT", "=POT"),
        ("'- a", "- a"),
        ("'-5", "-5"),
        ("''90s", "''90s"),
        ("'90s", "'90s"),
        ("a;'=b", "a;'=b"),
        (None, ""),
        (12, "12"),
    ],
)
def test_the_apostrophe_that_keeps_a_formula_a_text(cell, read):
    assert values.text(cell) == read


@pytest.mark.parametrize(
    ("cell", "read"),
    [
        ("a, b", ["a", "b"]),
        (r"a\, b, c", ["a, b", "c"]),
        ("a, a,, b", ["a", "b"]),
        ("Πηλός &amp; Σία", ["Πηλός & Σία"]),
        ("", []),
    ],
)
def test_a_list(cell, read):
    assert values.listed(cell) == read


@pytest.mark.parametrize(
    ("cell", "read"),
    [
        ("24,80", Decimal("24.8")),
        ("24.80", Decimal("24.8")),
        # It never writes a mark for thousands.
        ("1,250", Decimal("1.25")),
        ("1.250", Decimal("1.25")),
        ("-2", Decimal(-2)),
        ("", None),
        ("parent", "parent"),
        ("1.250,00", "1.250,00"),
    ],
)
def test_a_number(cell, read):
    assert adapted.number(cell) == read


@pytest.mark.parametrize(
    ("cell", "read"),
    [
        ("2026-01-02 9:05:00", "2026-01-02T09:05:00+02:00"),
        ("2026-07-02 0:00:00", "2026-07-02T00:00:00+03:00"),
        ("2026-01-02", "2026-01-02T00:00:00+02:00"),
        ("1/2/2026", None),
        ("2026-13-01", None),
    ],
)
def test_a_date_is_in_the_time_of_the_shop(settings, cell, read):
    settings.TIME_ZONE = "Europe/Athens"

    found = values.moment(cell)

    assert (found and found.isoformat()) == read


def test_a_name_without_its_markup():
    assert adapted.plain_name("Κούπα &amp; <b>πιάτο</b>  ") == "Κούπα & πιάτο"


@pytest.mark.parametrize(
    ("parts", "html"),
    [
        ([r"a\nb\n\nc"], "<p>a<br>b</p>\n<p>c</p>"),
        # The two characters, as in a path of Windows.
        ([r"C:\\nea"], r"<p>C:\nea</p>"),
        (["short", "long"], "<p>short</p>\n<p>long</p>"),
        (["<p>a</p>"], "<p>a</p>"),
        (
            [r"a<ul>\n<li>b</li>\n</ul>c"],
            "<p>a</p>\n<ul>\n<li>b</li>\n</ul>\n<p>c</p>",
        ),
        (["<strong>a</strong> b"], "<p><strong>a</strong> b</p>"),
        (["<!-- wp:paragraph --><p>a</p><!-- /wp:paragraph -->"], "<p>a</p>"),
    ],
)
def test_the_paragraphs_that_wordpress_makes(parts, html):
    assert values.description(parts) == (html, [], [])


@pytest.mark.parametrize(
    ("given", "left", "codes"),
    [
        ('[gallery ids="1"]a', "<p>a</p>", ["gallery"]),
        ("[vc_row][vc_column]a[/vc_column][/vc_row]", "<p>a</p>", None),
        ("[box]a[/box]", "<p>a</p>", ["box"]),
        ("[8 x 10 cm] [new] [νέο]", "<p>[8 x 10 cm] [new] [νέο]</p>", []),
    ],
)
def test_the_shortcodes(given, left, codes):
    html, found, _lost = values.description([given])

    assert html == left
    assert found == (["vc_row", "vc_column"] if codes is None else codes)


def test_markup_that_cannot_be_published():
    html, _codes, lost = values.description(
        ['a<script>x()</script><iframe src="https://e.example/1"></iframe>']
    )

    assert html == "<p>a</p>"
    assert lost == ["<iframe src>", "<script>"]


@pytest.mark.parametrize("piece", ["<!--", "<img ", "<hr", "<p", "[a ", "\n "])
def test_a_text_that_never_ends_what_it_begins_takes_no_time(piece):
    """One check runs at a time, for every store."""
    started = time.monotonic()

    values.description([piece * 200_000])
    adapted.plain_name(piece * 200_000)

    assert time.monotonic() - started < 10
