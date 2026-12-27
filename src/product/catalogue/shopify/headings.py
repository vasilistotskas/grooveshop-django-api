"""The columns of Shopify's product export by their headings.

Shopify renamed most of them and still takes the older ones, so a file can have
either (https://help.shopify.com/en/manual/products/import-export/using-csv).
The names now are those of its sample file (``product_template.csv`` on that
page). The older ones are those of its partners' samples
(https://github.com/shopifypartners/product-csvs).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

#: Column to its headings, the one of now first.
_HEADINGS: dict[str, tuple[str, ...]] = {
    "handle": ("URL handle", "Handle"),
    "title": ("Title",),
    "description": ("Description", "Body (HTML)"),
    "vendor": ("Vendor",),
    "product_category": ("Product category", "Standardized Product Type"),
    "type": ("Type", "Custom Product Type"),
    "tags": ("Tags",),
    "published": ("Published on online store", "Published"),
    "status": ("Status",),
    "sku": ("SKU", "Variant SKU"),
    # The help calls it Barcodes; the sample and the changelog of September
    # 2026, when one became up to twenty, Variant Barcodes.
    "barcode": ("Variant Barcodes", "Barcodes", "Barcode", "Variant Barcode"),
    "price": ("Price", "Variant Price"),
    "compare_at_price": ("Compare-at price", "Variant Compare At Price"),
    "cost": ("Cost per item",),
    "charge_tax": ("Charge tax", "Variant Taxable"),
    "tax_code": ("Tax code", "Variant Tax Code"),
    "inventory_qty": ("Inventory quantity", "Variant Inventory Qty"),
    "inventory_tracker": ("Inventory tracker", "Variant Inventory Tracker"),
    "inventory_policy": (
        "Continue selling when out of stock",
        "Variant Inventory Policy",
    ),
    "fulfillment_service": (
        "Fulfillment service",
        "Variant Fulfillment Service",
    ),
    "requires_shipping": ("Requires shipping", "Variant Requires Shipping"),
    "weight": ("Weight value (grams)", "Variant Grams"),
    "weight_unit": ("Weight unit for display", "Variant Weight Unit"),
    "length": ("Packed product length",),
    "width": ("Packed product width",),
    "height": ("Packed product height",),
    "dimension_unit": ("Packed product dimension unit",),
    "image_src": ("Product image URL", "Image Src"),
    "image_position": ("Image position",),
    "image_alt": ("Image alt text",),
    "variant_image": ("Variant image URL", "Variant Image"),
    "gift_card": ("Gift card",),
    "seo_title": ("SEO title",),
    "seo_description": ("SEO description",),
    "unit_price_total": ("Unit price total measure",),
    "unit_price_total_unit": ("Unit price total measure unit",),
    "unit_price_base": ("Unit price base measure",),
    "unit_price_base_unit": ("Unit price base measure unit",),
}
_COLUMNS = {
    heading.lower(): column
    for column, headings in _HEADINGS.items()
    for heading in headings
}

#: Those that a supplier's own list is not likely to have.
_ITS_OWN = frozenset(
    {
        "vendor",
        "product_category",
        "compare_at_price",
        "cost",
        "charge_tax",
        "tax_code",
        "inventory_qty",
        "inventory_tracker",
        "inventory_policy",
        "fulfillment_service",
        "requires_shipping",
        "weight",
        "weight_unit",
        "image_src",
        "image_position",
        "image_alt",
        "variant_image",
        "gift_card",
        "seo_title",
        "seo_description",
    }
)

_OPTION = re.compile(r"option([1-9]) (name|value|linked to)")
#: What a market has of its own, before the market's name. The help writes the
#: price before a discount in both ways.
_OF_A_MARKET = (
    "price / ",
    "compare-at price / ",
    "compare at price / ",
    "included / ",
)
_METAFIELD = re.compile(r".*\((?:product|variant)\.metafields\..+\)")


@dataclass
class Headings:
    """Where each column of a file is."""

    places: dict[str, int] = field(default_factory=dict)
    #: (the place of the name, that of the value) of each option.
    options: list[tuple[int, int]] = field(default_factory=list)
    markets: list[int] = field(default_factory=list)
    metafields: list[int] = field(default_factory=list)
    unknown: list[int] = field(default_factory=list)


def read_headings(keys: Sequence[str]) -> Headings:
    """What the headings *keys*, in lower case, are."""
    found = Headings()
    options: dict[str, dict[str, int]] = {}
    for place, key in enumerate(keys):
        if key in _COLUMNS:
            found.places[_COLUMNS[key]] = place
        elif match := _OPTION.fullmatch(key):
            options.setdefault(match[1], {})[match[2]] = place
        elif key.startswith(_OF_A_MARKET):
            found.markets.append(place)
        elif _METAFIELD.fullmatch(key):
            found.metafields.append(place)
        elif key:
            found.unknown.append(place)
    found.options = [
        (parts["name"], parts["value"])
        for _number, parts in sorted(options.items())
        if {"name", "value"} <= parts.keys()
    ]
    return found


def is_export(keys: Sequence[str]) -> bool:
    """Whether the headings *keys*, in lower case, are of Shopify's product
    export."""
    found = read_headings(keys)
    its_own = len(found.places.keys() & _ITS_OWN) + bool(found.options)
    return "handle" in found.places and its_own > 1


def known(keys: Iterable[str]) -> int:
    """How many of *keys* are headings of its export."""
    return sum(key in _COLUMNS for key in keys)
