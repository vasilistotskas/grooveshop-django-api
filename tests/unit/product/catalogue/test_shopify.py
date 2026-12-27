"""How headings and row groups of Shopify's product export are read."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.utils import translation

from product.catalogue.adapted import TAXED, UNKNOWN, UNTAXED, Answers
from product.catalogue.reading import KEYS, Line, Table
from product.catalogue.shopify import rows as shopify_rows
from product.catalogue.shopify import values as shopify_values
from product.catalogue.shopify.gathered import gather
from product.catalogue.shopify.headings import is_export, known, read_headings

NEW_HEADINGS = [
    "url handle",
    "title",
    "description",
    "vendor",
    "product category",
    "type",
    "tags",
    "published on online store",
    "status",
    "sku",
    "barcodes",
    "option1 name",
    "option1 value",
    "option1 linked to",
    "option2 name",
    "option2 value",
    "option3 name",
    "option3 value",
    "price",
    "compare-at price",
    "cost per item",
    "charge tax",
    "tax code",
    "inventory quantity",
    "inventory tracker",
    "continue selling when out of stock",
    "fulfillment service",
    "requires shipping",
    "weight value (grams)",
    "weight unit for display",
    "packed product length",
    "packed product width",
    "packed product height",
    "packed product dimension unit",
    "product image url",
    "image position",
    "image alt text",
    "variant image url",
    "gift card",
    "seo title",
    "seo description",
]

OLD_HEADINGS = [
    "handle",
    "title",
    "body (html)",
    "vendor",
    "standardized product type",
    "custom product type",
    "tags",
    "published",
    "status",
    "variant sku",
    "variant barcode",
    "option1 name",
    "option1 value",
    "option2 name",
    "option2 value",
    "option3 name",
    "option3 value",
    "variant price",
    "variant compare at price",
    "cost per item",
    "variant taxable",
    "variant tax code",
    "variant inventory qty",
    "variant inventory tracker",
    "variant inventory policy",
    "variant fulfillment service",
    "variant requires shipping",
    "variant grams",
    "variant weight unit",
    "packed product length",
    "packed product width",
    "packed product height",
    "packed product dimension unit",
    "image src",
    "image position",
    "image alt text",
    "variant image",
    "gift card",
    "seo title",
    "seo description",
]


def _table(keys: list[str], *rows: list[str]) -> Table:
    lowered = [key.lower() for key in keys]
    return Table(
        keys=lowered,
        headings=keys,
        rows=iter(
            Line(number, cells) for number, cells in enumerate(rows, start=2)
        ),
    )


def test_old_and_new_headings_map_to_the_same_columns():
    new = read_headings(NEW_HEADINGS)
    old = read_headings(OLD_HEADINGS)

    assert is_export(NEW_HEADINGS)
    assert is_export(OLD_HEADINGS)
    assert new.unknown == []
    assert old.unknown == []
    assert new.places.keys() == old.places.keys()
    assert len(new.options) == 3
    assert len(old.options) == 3
    assert known(NEW_HEADINGS) == len(NEW_HEADINGS) - 1  # option1 linked to
    assert known(OLD_HEADINGS) == len(OLD_HEADINGS)


def test_barcode_singular_heading_is_recognised():
    found = read_headings(["handle", "title", "barcode", "vendor"])

    assert found.places["barcode"] == 2
    assert found.unknown == []


def test_markets_metafields_and_google_shopping_are_classified():
    keys = [
        "url handle",
        "title",
        "vendor",
        "price / greece",
        "compare-at price / greece",
        "included / international",
        "color (product.metafields.shopify.color-pattern)",
        "variant.metafields.custom.batch",
        "google shopping / condition",
        "mystery column",
    ]

    found = read_headings(keys)

    assert found.markets == [3, 4, 5]
    assert found.metafields == [6, 7]
    assert found.google_shopping == [8]
    assert found.unknown == [9]


@pytest.mark.parametrize(
    "keys",
    [
        sorted(KEYS),
        ["sku", "stock", "tags", "images"],
        # WooCommerce headings.
        [
            "id",
            "type",
            "sku",
            "name",
            "published",
            "regular price",
            "tax class",
        ],
        # A generic sheet with a handle column alone.
        ["handle", "sku", "title", "price"],
    ],
)
def test_what_is_not_a_shopify_export(keys):
    assert not is_export(keys)


def test_default_title_is_a_single_product_not_a_variant_group():
    table = _table(
        [
            "URL handle",
            "Title",
            "Option1 name",
            "Option1 value",
            "Price",
            "Charge tax",
        ],
        [
            "ceramic-mug",
            "Ceramic Mug",
            "Title",
            "Default Title",
            "15.00",
            "true",
        ],
    )

    gathered = gather(table)

    assert len(gathered.groups) == 1
    group = gathered.groups[0]
    assert group.handle == "ceramic-mug"
    assert not group.is_variant_group
    assert not group.is_gift_card
    assert len(group.variants) == 1
    assert gathered.taxes == {TAXED: 1}


def test_three_options_twelve_variants_and_extra_pictures():
    colors = ("Red", "Blue")
    sizes = ("S", "M", "L")
    materials = ("Cotton", "Linen")
    keys = [
        "URL handle",
        "Title",
        "Option1 name",
        "Option1 value",
        "Option2 name",
        "Option2 value",
        "Option3 name",
        "Option3 value",
        "SKU",
        "Price",
        "Charge tax",
        "Product image URL",
        "Image position",
        "Image alt text",
    ]
    rows: list[list[str]] = []
    idx = 0
    for color in colors:
        for size in sizes:
            for mat in materials:
                idx += 1
                is_first = idx == 1
                rows.append(
                    [
                        "linen-shirt",
                        "Linen Shirt" if is_first else "",
                        "Color" if is_first else "",
                        color,
                        "Size" if is_first else "",
                        size,
                        "Material" if is_first else "",
                        mat,
                        f"SHIRT-{idx}",
                        "39.00",
                        "true",
                        f"https://cdn.example/p{idx}.jpg" if idx <= 2 else "",
                        str(idx) if idx <= 2 else "",
                        f"Alt {idx}" if idx <= 2 else "",
                    ]
                )
    # Extra picture-only row with position 1 (should sort ahead of position 2).
    rows.append(
        [
            "linen-shirt",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "https://cdn.example/extra.jpg",
            "3",
            "Extra view",
        ]
    )

    gathered = gather(_table(keys, *rows))

    assert len(gathered.groups) == 1
    group = gathered.groups[0]
    assert group.is_variant_group
    assert len(group.variants) == 12
    assert group.variants[0].options == [
        ("Color", "Red"),
        ("Size", "S"),
        ("Material", "Cotton"),
    ]
    assert group.variants[-1].options == [
        ("Color", "Blue"),
        ("Size", "L"),
        ("Material", "Linen"),
    ]
    assert group.gallery() == [
        ("https://cdn.example/p1.jpg", "Alt 1"),
        ("https://cdn.example/p2.jpg", "Alt 2"),
        ("https://cdn.example/extra.jpg", "Extra view"),
    ]
    assert gathered.taxes == {TAXED: 12}


def test_more_pictures_than_variants_orders_by_image_position():
    keys = [
        "Handle",
        "Title",
        "Option1 Name",
        "Option1 Value",
        "Variant Price",
        "Image Src",
        "Image Position",
        "Image Alt Text",
    ]
    table = _table(
        keys,
        [
            "vase",
            "Clay Vase",
            "Title",
            "Default Title",
            "25.00",
            "https://cdn.example/3.jpg",
            "3",
            "Third",
        ],
        [
            "vase",
            "",
            "",
            "",
            "",
            "https://cdn.example/1.jpg",
            "1",
            "First",
        ],
        [
            "vase",
            "",
            "",
            "",
            "",
            "https://cdn.example/2.jpg",
            "2",
            "Second",
        ],
    )

    gathered = gather(table)

    group = gathered.groups[0]
    assert not group.is_variant_group
    assert len(group.variants) == 1
    assert group.gallery() == [
        ("https://cdn.example/1.jpg", "First"),
        ("https://cdn.example/2.jpg", "Second"),
        ("https://cdn.example/3.jpg", "Third"),
    ]
    assert gathered.taxes == {UNKNOWN: 1}


def test_gift_card_is_flagged_and_excluded_from_tax_counts():
    keys = [
        "URL handle",
        "Title",
        "Gift card",
        "Charge tax",
        "Price",
    ]
    table = _table(
        keys,
        ["gift-50", "Gift Card 50", "true", "false", "50.00"],
        ["book", "Art Book", "false", "false", "20.00"],
    )

    gathered = gather(table)

    assert [g.is_gift_card for g in gathered.groups] == [True, False]
    assert gathered.taxes == {UNTAXED: 1}


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("", (None, None, None)),
        # Valid EAN-13 (check digit 4).
        ("5201234567894", ("5201234567894", None, None)),
        ("gtin:5201234567894", ("5201234567894", None, None)),
        ("'5201234567894", ("5201234567894", None, None)),
        # Multiple barcodes: first invalid, second valid GTIN.
        (
            "mpn:ABC-123; ean:5201234567894; upc:012345678905",
            ("5201234567894", None, None),
        ),
        # None is a valid GTIN -> first becomes MPN with warning.
        ("ABC-123; DEF-456", (None, "ABC-123", "ABC-123")),
        ("mpn:PART-99", (None, "PART-99", "PART-99")),
        # Escaped semicolon and colon stay literal.
        (r"PART\;1\:A", (None, "PART;1:A", "PART;1:A")),
    ],
)
def test_barcodes_parsing(cell, expected):
    assert shopify_values.barcodes(cell) == expected


def test_tags_splitting():
    assert shopify_values.tags(" summer , cotton, summer, , handmade ") == [
        "summer",
        "cotton",
        "handmade",
    ]


def test_description_sanitises_and_reports_lost_markup():
    html, lost = shopify_values.description(
        "<p>Hello</p><script>bad()</script>"
    )

    assert html == "<p>Hello</p>"
    assert lost == ["<script>"]


def _adapt(keys: list[str], *rows: list[str], with_vat: bool = True):
    with translation.override("en"):
        gathered = gather(_table(keys, *rows))
        answers = Answers(
            prices_with_vat=with_vat,
            vat={TAXED: "24.0", UNTAXED: "0.0", UNKNOWN: "24.0"},
            language="el",
        )
        out = shopify_rows.adapted(gathered, answers)
        lines = list(out.rows)
        return (
            out,
            [dict(zip(out.keys, line.cells, strict=False)) for line in lines],
            lines,
        )


def test_price_and_compare_at_price_discount_and_zero_sale():
    keys = ["URL handle", "Title", "Price", "Compare-at price", "Charge tax"]
    _out, dicts, lines = _adapt(
        keys,
        ["on-sale", "Sale Mug", "20.00", "25.00", "true"],
        ["no-sale", "Plain Mug", "20.00", "", "true"],
        ["lower-cap", "Lower Cap", "20.00", "15.00", "true"],
        ["free-sale", "Free Mug", "0.00", "10.00", "true"],
        ["bad-cap", "Bad Cap", "20.00", "abc", "true"],
    )

    assert (dicts[0]["price_gross"], dicts[0]["discount_percent"]) == (
        Decimal("25.00"),
        Decimal("20.00"),
    )
    assert (dicts[1]["price_gross"], dicts[1]["discount_percent"]) == (
        Decimal("20.00"),
        Decimal(0),
    )
    assert (dicts[2]["price_gross"], dicts[2]["discount_percent"]) == (
        Decimal("20.00"),
        Decimal(0),
    )
    assert (dicts[3]["price_gross"], dicts[3]["discount_percent"]) == (
        Decimal("10.00"),
        Decimal("100.00"),
    )
    assert any(
        "for free" in p.text
        for p in lines[3].told
        if p.column == "discount_percent"
    )
    assert dicts[4]["discount_percent"] == Decimal(0)
    assert any(
        "compare-at price" in p.text.lower()
        for p in lines[4].told
        if p.column == "discount_percent"
    )


@pytest.mark.parametrize(
    ("status", "published", "expected"),
    [
        ("active", "true", None),
        ("draft", "true", "0"),
        ("archived", "true", "0"),
        ("active", "false", "0"),
        ("draft", "false", "0"),
    ],
)
def test_active_requires_active_status_and_published_true(
    status, published, expected
):
    keys = [
        "URL handle",
        "Title",
        "Status",
        "Published on online store",
        "Price",
    ]
    _out, [row], _lines = _adapt(keys, ["mug", "Mug", status, published, "10"])

    assert row["active"] == expected


def test_weight_and_packed_dimensions_cm_and_inches():
    keys = [
        "URL handle",
        "Title",
        "Price",
        "Weight value (grams)",
        "Packed product length",
        "Packed product width",
        "Packed product height",
        "Packed product dimension unit",
    ]
    _out, dicts, lines = _adapt(
        keys,
        ["cm-box", "CM Box", "10", "350", "20", "15", "10", "cm"],
        ["in-box", "IN Box", "10", "1000", "10", "5", "2", "in"],
        ["bad-unit", "Bad Unit", "10", "500", "10", "5", "2", "ft"],
    )

    assert (
        dicts[0]["weight_kg"],
        dicts[0]["length_cm"],
        dicts[0]["width_cm"],
        dicts[0]["height_cm"],
    ) == (Decimal("0.35"), Decimal(20), Decimal(15), Decimal(10))
    assert (
        dicts[1]["weight_kg"],
        dicts[1]["length_cm"],
        dicts[1]["width_cm"],
        dicts[1]["height_cm"],
    ) == (Decimal(1), Decimal("25.4"), Decimal("12.7"), Decimal("5.08"))
    assert dicts[2]["length_cm"] is None
    assert any(p.column == "length_cm" for p in lines[2].told)


def test_variant_image_comes_first_with_aligned_alts():
    keys = [
        "URL handle",
        "Title",
        "Option1 name",
        "Option1 value",
        "Price",
        "Product image URL",
        "Image position",
        "Image alt text",
        "Variant image URL",
    ]
    _out, dicts, _lines = _adapt(
        keys,
        [
            "tee",
            "Cotton Tee",
            "Color",
            "Red",
            "20",
            "https://cdn.example/front.jpg",
            "1",
            "Front view",
            "https://cdn.example/red.jpg",
        ],
        [
            "tee",
            "",
            "",
            "Blue",
            "20",
            "https://cdn.example/red.jpg",
            "2",
            "Red tee",
            "https://cdn.example/blue.jpg",
        ],
        [
            "tee",
            "",
            "",
            "",
            "",
            "https://cdn.example/blue.jpg",
            "3",
            "Blue tee",
            "",
        ],
    )

    assert dicts[0]["images"] == (
        "https://cdn.example/red.jpg | https://cdn.example/front.jpg | "
        "https://cdn.example/blue.jpg"
    )
    assert dicts[0]["image_alt_el"] == "Red tee | Front view | Blue tee"
    assert dicts[1]["images"] == (
        "https://cdn.example/blue.jpg | https://cdn.example/front.jpg | "
        "https://cdn.example/red.jpg"
    )
    assert dicts[1]["image_alt_el"] == "Blue tee | Front view | Red tee"


def test_negative_stock_becomes_zero_with_warning():
    keys = ["URL handle", "Title", "Price", "Inventory quantity"]
    _out, [row], [line] = _adapt(keys, ["mug", "Mug", "10", "-3"])

    assert row["stock"] == Decimal(0)
    assert any(p.column == "stock" and "0" in p.text for p in line.told)


def test_untaxed_warns_and_markets_metafields_gift_card_are_listed():
    keys = [
        "URL handle",
        "Title",
        "Price",
        "Charge tax",
        "Gift card",
        "Price / Greece",
        "Color (product.metafields.shopify.color-pattern)",
        "Product category",
    ]
    out, _dicts, lines = _adapt(
        keys,
        ["gift", "Gift 50", "50", "false", "true", "", "", ""],
        [
            "book",
            "Book",
            "15",
            "false",
            "false",
            "16.00",
            "Blue",
            "Media > Books",
        ],
    )

    assert lines[0].left_out == "shopify:gift"
    assert "gift card" in lines[0].told[0].text.lower()
    assert any(p.column == "vat" for p in lines[1].told)
    remarks = "\n".join(str(r) for r in out.remarks)
    assert "Prices per market are not taken over:" in remarks
    assert "Metafields are not taken over:" in remarks
    assert "Your store has no place for this" in remarks
