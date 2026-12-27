"""How headings and row groups of Shopify's product export are read."""

from __future__ import annotations

import pytest

from product.catalogue.adapted import TAXED, UNKNOWN, UNTAXED
from product.catalogue.reading import KEYS, Line, Table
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
