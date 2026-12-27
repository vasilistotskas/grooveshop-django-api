"""How the headings, the cells and the rows of Shopify's product export are
read."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from django.utils import translation

from product.catalogue.adapted import UNKNOWN, UNTAXED, Answers
from product.catalogue.reading import KEYS, Line, Table
from product.catalogue.shopify import values
from product.catalogue.shopify.gathered import TAXED, Gathered, gather
from product.catalogue.shopify.headings import is_export, known, read_headings
from product.catalogue.shopify.rows import adapted

FILES = Path(__file__).parents[3] / "fixtures" / "shopify"
NAMES = ["products.csv", "products_older_names.csv"]


def first_row(name: str) -> list[str]:
    with (FILES / name).open(encoding="utf-8", newline="") as file:
        return [heading.lower() for heading in next(csv.reader(file))]


# -- the headings -----------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_every_heading_of_shopifys_own_files_is_known(name):
    keys = first_row(name)

    found = read_headings(keys)

    assert is_export(keys)
    assert [keys[place] for place in found.unknown if "google" in keys[place]]
    assert not [
        keys[place]
        for place in found.unknown
        if not keys[place].startswith("google shopping / ")
        and "linked to" not in keys[place]
    ]
    assert len(found.options) == 3
    assert len(found.metafields) == 1


def test_both_have_the_same_columns():
    now, older = (read_headings(first_row(name)) for name in NAMES)

    assert now.places.keys() == older.places.keys()


@pytest.mark.parametrize(
    "heading",
    ["variant barcodes", "barcodes", "barcode", "variant barcode"],
)
def test_the_names_of_the_barcodes(heading):
    assert read_headings([heading]).places == {"barcode": 0}


@pytest.mark.parametrize(
    "heading",
    [
        "price / south america",
        "compare-at price / international",
        "compare at price / south america",
        "included / international",
    ],
)
def test_what_a_market_has_of_its_own(heading):
    assert read_headings([heading]).markets == [0]


@pytest.mark.parametrize(
    "keys",
    [
        sorted(KEYS),
        ["sku", "stock", "tags", "images"],
        ["id", "type", "sku", "name", "published", "regular price"],
        # A supplier's own list.
        ["handle", "sku", "title", "price"],
        # Without the handle no row says what it is of.
        ["title", "vendor", "charge tax", "price"],
    ],
)
def test_what_is_no_product_file_of_shopify(keys):
    assert not is_export(keys)


def test_a_file_with_only_some_of_its_columns():
    keys = ["handle", "title", "option1 name", "option1 value", "charge tax"]

    assert is_export(keys)
    assert known(keys) == 3


# -- the cells --------------------------------------------------------------


@pytest.mark.parametrize(
    ("cell", "gtin", "other"),
    [
        ("", None, None),
        ("5201234567894", "5201234567894", None),
        ("gtin:5201234567894", "5201234567894", None),
        # As the sample writes two.
        ("ean:5201234567894; upc:036000291452", "5201234567894", None),
        ("asin:B08N5WRWNW; upc:036000291452", "036000291452", None),
        ("isbn:978-960-7037-01-5", "9789607037015", None),
        ("ABC-123; DEF-456", None, "ABC-123"),
        # Only the type isbn has hyphens that are not its own.
        ("978-960-7037-01-5", None, "978-960-7037-01-5"),
        (r"PART\;1\:A\\B", None, r"PART;1:A\B"),
        ("'5201234567894", "5201234567894", None),
        ("ean:'00123", None, "00123"),
        (";;", None, None),
    ],
)
def test_the_barcodes_of_a_variant(cell, gtin, other):
    assert values.barcodes(cell) == (gtin, other)


@pytest.mark.parametrize(
    ("cell", "code"),
    [("'00123", "00123"), ("'90s", "90s"), ("'A1", "'A1"), ("A'1", "A'1")],
)
def test_the_apostrophe_that_keeps_a_number_a_text(cell, code):
    assert values.code(cell) == code


def test_a_list_of_tags():
    assert values.tags(" summer , cotton, summer, , handmade ") == [
        "summer",
        "cotton",
        "handmade",
    ]


def test_markup_that_cannot_be_published():
    assert values.description("<p>a</p><script>x()</script>") == (
        "<p>a</p>",
        ["<script>"],
    )


# -- the rows ---------------------------------------------------------------

ONE = {"URL handle": "mug", "Title": "Mug", "Price": "10"}
SHIRT = {
    "URL handle": "shirt",
    "Title": "Shirt",
    "Option1 name": "Size",
    "Option1 value": "S",
    "Price": "10",
}
NEXT = {"URL handle": "shirt", "Option1 value": "M", "Price": "10"}


class Read:
    """What becomes of *rows*, a file with the columns they name."""

    def __init__(
        self, *rows: dict[str, Any], columns: tuple[str, ...] = ()
    ) -> None:
        self.headings = list(
            dict.fromkeys([*(key for row in rows for key in row), *columns])
        )
        self.lines = [
            Line(number, [row.get(key) for key in self.headings])
            for number, row in enumerate(rows, start=2)
        ]
        with translation.override("en"):
            table = adapted(
                self._table(),
                self.gathered,
                Answers(
                    prices_with_vat=True,
                    vat={TAXED: "24.0", UNTAXED: "0.0", UNKNOWN: "24.0"},
                    language="el",
                    brand_attribute="",
                ),
            )
            self.rows = list(table.rows)
        self.called = table.called
        self.remarks = [str(each) for each in table.remarks]
        self.cells = [
            dict(zip(table.keys, line.cells, strict=False))
            for line in self.rows
        ]

    def _table(self) -> Table:
        return Table(
            keys=[each.lower() for each in self.headings],
            rows=iter(self.lines),
            headings=self.headings,
        )

    @property
    def gathered(self) -> Gathered:
        return gather(self._table())

    def told(self, place: int = 0) -> list[tuple[str, str, bool]]:
        """(what the merchant calls the column, the text, whether it blocks)
        of what is said of a row."""
        return [
            (self.called.get(each.column, each.column), each.text, each.blocks)
            for each in self.rows[place].told
        ]


def test_a_product_without_options_is_no_group():
    read = Read(
        ONE | {"Option1 name": "Title", "Option1 value": "Default Title"}
    )

    [row] = read.cells
    assert row["external_reference"] == "shopify:mug"
    assert (row["variant_group"], row["attributes"]) == (None, None)
    assert row["name_el"] == "Mug"


def test_three_options_and_twelve_variants():
    rows = [
        {
            "URL handle": "shirt",
            "Option1 value": color,
            "Option2 value": size,
            "Option3 value": fit,
        }
        for color in ("Red", "Blue")
        for size in ("S", "M", "L")
        for fit in ("Slim", "Wide")
    ]
    rows[0] |= {"Title": "Shirt"} | {
        f"Option{number} name": name
        for number, name in enumerate(("Color", "Size", "Fit"), start=1)
    }
    more = {"URL handle": "shirt", "Product image URL": "https://a.example/1"}

    read = Read(*rows, more)

    assert len(read.cells) == 12
    last = read.cells[-1]
    assert last["name_el"] == "Shirt - Blue, L, Wide"
    assert last["external_reference"] == "shopify:shirt/Blue/L/Wide"
    assert last["variant_group"] == "shopify:shirt"
    assert last["attributes"] == "Color: Blue; Size: L; Fit: Wide"
    assert {row["images"] for row in read.cells} == {"https://a.example/1"}


def test_the_rows_of_a_handle_that_comes_back():
    read = Read(SHIRT, ONE, NEXT)

    assert [row["external_reference"] for row in read.cells] == [
        "shopify:shirt/S",
        "shopify:mug",
        "shopify:shirt/M",
    ]


def test_the_pictures_are_in_shopifys_order_and_its_own_is_first():
    def picture(number: int, place: str) -> dict[str, str]:
        return {
            "Product image URL": f"https://a.example/{number}",
            "Image position": place,
            "Image alt text": f"Picture {number}",
        }

    read = Read(
        SHIRT | picture(3, "3"),
        NEXT | picture(1, "1") | {"Variant image URL": "https://a.example/2"},
        {"URL handle": "shirt"} | picture(2, "2"),
    )

    first, second = read.cells
    assert first["images"] == (
        "https://a.example/1 | https://a.example/2 | https://a.example/3"
    )
    assert second["images"] == (
        "https://a.example/2 | https://a.example/1 | https://a.example/3"
    )
    assert second["image_alt_el"] == "Picture 2 | Picture 1 | Picture 3"


def test_more_pictures_than_a_row_may_have(settings):
    settings.CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW = 1

    read = Read(
        ONE | {"Product image URL": "https://a.example/1"},
        {"URL handle": "mug", "Product image URL": "https://a.example/2"},
    )

    assert read.cells[0]["images"] == "https://a.example/1"
    assert read.told()[0] == (
        "Product image URL",
        "It has 2 pictures. The first 1 are taken.",
        False,
    )


# -- a file that was cut, or that a spreadsheet changed ---------------------

NO_START = (
    "The first row of this product is not in the file. It has the name, the "
    "texts and the names of the options: keep all the rows of a product in one "
    "file."
)


def test_a_file_that_starts_in_the_middle_of_a_product():
    read = Read(
        NEXT | {"SKU": "SHIRT-M"},
        {"URL handle": "shirt", "Product image URL": "https://a.example/1"},
        ONE,
        columns=("Option1 name",),
    )

    cut, whole = read.cells
    assert cut == dict.fromkeys(cut) | {
        "sku": "SHIRT-M",
        "external_reference": "shopify:shirt/M",
    }
    assert read.told(0) == [("URL handle", NO_START, True)]
    assert (whole["name_el"], read.told(1)) == ("Mug", [])


def test_a_picture_alone_does_not_replace_those_of_the_product():
    read = Read(
        {"URL handle": "mug", "Product image URL": "https://a.example/2"},
        columns=("Title",),
    )

    assert read.cells[0]["images"] is None
    assert read.told() == [("URL handle", NO_START, True)]


def test_an_option_without_a_name():
    read = Read(SHIRT | {"Option1 name": ""}, NEXT | {"Option1 name": "Size"})

    said = (
        "Option1 value",
        (
            "This option has no name. Shopify writes it in the first row of the "
            "product."
        ),
        True,
    )
    assert read.told(0) == [said]
    assert read.cells[1]["attributes"] == "Size: M"
    assert read.told(1) == []


def test_a_row_without_a_handle():
    read = Read(ONE | {"URL handle": ""}, ONE)

    assert read.told(0) == [
        ("URL handle", "The row does not say which product it is of.", True)
    ]
    assert read.told(1) == []


# -- money ------------------------------------------------------------------

TWO_READINGS = (
    "Write it without a mark for thousands and with two decimals: 1.250 can "
    "be 1250 or 1,25."
)


@pytest.mark.parametrize("cell", ["1,250", "1.250"])
def test_a_price_that_can_be_two_numbers_reaches_the_check_as_it_is(cell):
    read = Read(ONE | {"Price": cell, "Compare-at price": "2000"})

    [row] = read.cells
    # Which refuses it: ``test_import_shopify``.
    assert (row["price_gross"], row["discount_percent"]) == (cell, None)


@pytest.mark.parametrize(
    ("cell", "why"),
    [
        ("1,250", TWO_READINGS),
        ("1.250", TWO_READINGS),
        (
            "1.250,00",
            "Write the number with one mark for its decimals, as 12,50.",
        ),
        ("abc", "This is not a number."),
    ],
)
def test_a_price_before_the_discount_that_cannot_be_read(cell, why):
    read = Read(ONE | {"Compare-at price": cell})

    assert read.told() == [("Compare-at price", why, True)]


def test_a_number_of_the_spreadsheets_own_is_one():
    read = Read(ONE | {"Price": 1.255, "Compare-at price": 2})

    assert read.cells[0]["price_gross"] == Decimal(2)
    assert read.cells[0]["discount_percent"] == Decimal("37.25")


@pytest.mark.parametrize(
    ("now", "before", "price", "percent"),
    [
        ("20.00", "25.00", "25", "20"),
        ("20.00", "", "20", "0"),
        ("20.00", "15.00", "20", "0"),
        ("20.00", "20.00", "20", "0"),
        ("0.00", "10.00", "10", "100"),
        ("12,50", "25", "25", "50"),
    ],
)
def test_the_higher_price_and_what_is_off_it(now, before, price, percent):
    read = Read(ONE | {"Price": now, "Compare-at price": before})

    [row] = read.cells
    assert row["price_gross"] == Decimal(price)
    assert row["discount_percent"] == Decimal(percent)


def test_a_product_shopify_charges_no_tax_on():
    read = Read(
        ONE | {"Charge tax": "FALSE"}, ONE | {"URL handle": "b"}, columns=()
    )

    assert [row["vat"] for row in read.cells] == ["0.0", "24.0"]
    assert read.told(0) == [
        (
            "Charge tax",
            (
                "Shopify does not charge tax on this product. Check that this VAT "
                "rate is the right one."
            ),
            False,
        )
    ]
    assert read.gathered.questions == {
        "taxes": [(UNKNOWN, 1), (UNTAXED, 1)],
        "attributes": [],
    }


# -- stock ------------------------------------------------------------------

NOT_COUNTED = (
    "Shopify does not count the stock of this product, and your store always "
    "does. A new product starts with 0: write how many you have."
)
NO_NUMBER = (
    "The file does not say how many there are. A new product starts with 0: "
    "write how many you have."
)


@pytest.mark.parametrize(
    ("tracker", "quantity", "stock", "why"),
    [
        ("shopify", "12", 12, None),
        ("shopify", "0", 0, None),
        ("shopify", "-3", 0, "Shopify has -3. The stock here becomes 0."),
        ("shopify", "", None, NO_NUMBER),
        # As in the samples of its partners: the number says nothing then.
        ("", "0", None, NOT_COUNTED),
        ("", "1", None, NOT_COUNTED),
        ("", "", None, NOT_COUNTED),
        # The check refuses it: 1000 is not 1.
        ("shopify", "1,000", "1,000", None),
    ],
)
def test_how_many_there_are(tracker, quantity, stock, why):
    read = Read(
        ONE | {"Inventory tracker": tracker, "Inventory quantity": quantity}
    )

    assert read.cells[0]["stock"] == stock
    assert read.told() == (
        [] if why is None else [("Inventory quantity", why, False)]
    )


def test_a_file_that_does_not_say_who_counts():
    read = Read(ONE | {"Inventory quantity": "3"})

    assert (read.cells[0]["stock"], read.told()) == (3, [])


NO_STOCK = "The file does not say how many there are of a product"


def test_a_shop_with_several_locations_is_told_that_no_stock_comes():
    without, with_it = Read(ONE), Read(ONE | {"Inventory quantity": "3"})

    assert "stock" not in without.cells[0]
    assert [NO_STOCK in each for each in without.remarks] == [False, True]
    assert not any(NO_STOCK in each for each in with_it.remarks)


# -- what is no product here ------------------------------------------------


def test_what_is_not_shipped_is_left_out():
    guide = SHIRT | {"Requires shipping": "FALSE", "SKU": "PDF"}
    read = Read(
        guide,
        NEXT | {"Requires shipping": "false"},
        NEXT | {"Option1 value": "Print", "Requires shipping": "TRUE"},
        ONE,
    )

    assert [row.left_out for row in read.rows] == [
        "PDF",
        "shopify:shirt/M",
        "",
        "",
    ]
    assert read.told(0) == [
        (
            "",
            (
                "Shopify does not ship it: it is a file or a service, and your "
                "store sends goods."
            ),
            False,
        )
    ]
    assert read.cells[2]["name_el"] == "Shirt - Print"
    # Nobody is asked for the VAT of what does not come.
    assert read.gathered.taxes == {UNKNOWN: 2}


def test_a_gift_card_is_left_out_with_all_its_amounts():
    card = {"URL handle": "gift", "Option1 value": "20", "Price": "20"}
    read = Read(
        card | {"Title": "Gift", "Option1 name": "Amount", "Gift card": "TRUE"},
        card | {"Option1 value": "50"},
    )

    assert [row.left_out for row in read.rows] == [
        "shopify:gift/20",
        "shopify:gift/50",
    ]
    assert read.told(1) == [("", "It is a gift card, not a product.", False)]
    assert read.gathered.questions["taxes"] == []


@pytest.mark.parametrize(
    ("status", "published", "active"),
    [
        ("Active", "TRUE", None),
        ("active", True, None),
        ("", "", None),
        ("Draft", "TRUE", "0"),
        ("archived", "TRUE", "0"),
        ("active", "FALSE", "0"),
        # A spreadsheet writes it in its own language.
        ("active", "ΨΕΥΔΗΣ", "0"),
    ],
)
def test_only_what_shopify_shows_can_be_shown(status, published, active):
    read = Read(
        ONE | {"Status": status, "Published on online store": published}
    )

    assert read.cells[0]["active"] == active


# -- measures, codes and texts ----------------------------------------------


@pytest.mark.parametrize(
    ("cell", "weight", "said"),
    [
        ("350", "0.35", []),
        ("453.592", "0.453592", []),
        # What Shopify writes when nobody gave a weight.
        ("0", None, []),
        ("0.0", None, []),
        ("", None, []),
        (
            "1,250",
            "0.00125",
            [
                (
                    "Weight value (grams)",
                    "This is read as 1.25 and not as 1250.",
                    False,
                )
            ],
        ),
    ],
)
def test_the_weight(cell, weight, said):
    read = Read(ONE | {"Weight value (grams)": cell})

    assert read.cells[0]["weight_kg"] == (weight and Decimal(weight))
    assert read.told() == said


@pytest.mark.parametrize(
    ("unit", "length", "why"),
    [
        ("cm", "10", None),
        ("in", "25.4", None),
        ("", None, "the file does not say their unit."),
        ("ft", None, '"ft" is no unit of length that is known here.'),
    ],
)
def test_the_packed_sizes(unit, length, why):
    read = Read(
        ONE
        | {
            "Packed product length": "10",
            "Packed product width": "5",
            "Packed product height": "2",
            "Packed product dimension unit": unit,
        }
    )

    assert read.cells[0]["length_cm"] == (length and Decimal(length))
    # Once for the three of them.
    assert read.told() == (
        [
            (
                "Packed product length",
                f"Its sizes are not taken over: {why}",
                False,
            )
        ]
        if why
        else []
    )


def test_a_product_without_sizes_needs_no_unit():
    read = Read(
        ONE | {"Packed product length": "", "Packed product dimension unit": ""}
    )

    assert read.told() == []


def test_a_barcode_that_is_no_gtin():
    read = Read(ONE | {"Variant Barcodes": "WV-1"})

    assert (read.cells[0]["gtin"], read.cells[0]["mpn"]) == (None, "WV-1")
    assert read.told() == [
        (
            "Variant Barcodes",
            "WV-1 is not a valid GTIN, so it was put in MPN.",
            False,
        )
    ]


@pytest.mark.parametrize(
    ("heading", "column", "most"),
    [
        ("SEO title", "seo_title_el", 70),
        ("SEO description", "seo_description_el", 300),
        ("Image alt text", "image_alt_el", 255),
    ],
)
def test_a_text_longer_than_what_fits_here(heading, column, most):
    picture = {"Product image URL": "https://a.example/1"}
    read = Read(
        ONE | picture | {heading: "a" * (most + 1)},
        ONE | picture | {"URL handle": "b", heading: "a" * most},
    )

    assert [row[column] for row in read.cells] == [None, "a" * most]
    assert read.told(0) == [
        (
            heading,
            (
                f"It is not taken over: it has {most + 1} letters, and {most} fit "
                "here."
            ),
            False,
        )
    ]
    assert read.told(1) == []


def test_what_is_not_taken_over_is_named():
    read = Read(
        ONE
        | {
            "Price / Greece": "9",
            "Compare At Price / Greece": "12",
            "Material (product.metafields.custom.material)": "clay",
            "Unit price total measure": "250",
            "Product category": "Home",
            "Continue selling when out of stock": "CONTINUE",
            "Fulfillment service": "manual",
            "Collection": "Kitchen",
        }
    )

    assert read.remarks[2:] == [
        (
            "The prices of a market are not taken over: "
            '"Price / Greece" (1), "Compare At Price / Greece" (1).'
        ),
        (
            'The price per unit is not taken over: "Unit price total '
            'measure" (1). Your store works it out from the net quantity of a '
            "product."
        ),
        (
            "Metafields are not taken over: "
            '"Material (product.metafields.custom.material)" (1).'
        ),
        (
            "Your store has no place for this, so it is not taken over: "
            '"Product category" (1), "Continue selling when out of stock" (1), '
            '"Collection" (1).'
        ),
    ]


def test_a_merchant_reads_the_words_of_the_file():
    called = Read(ONE | {"SKU": "A"}).called

    assert [called[key] for key in ("name_el", "price", "price_gross")] == [
        "Title",
        "Price",
        "Price",
    ]
    # One that the file does not have goes by its title here, never its key.
    assert called["name_en"] == "Name (English)"
    assert not called.keys() & set(called.values())
