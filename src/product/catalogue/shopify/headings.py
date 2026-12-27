"""The columns of Shopify's product export by their headings.

Shopify renamed many of its CSV columns and still accepts the older ones, so
files with either set of headings exist. One table maps both.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

#: Column to its headings: current Shopify name first, older name(s) after.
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
    "barcode": ("Barcodes", "Barcode", "Variant Barcode"),
    "price": ("Price", "Variant Price"),
    "compare_at_price": ("Compare-at price", "Variant Compare At Price"),
    "cost": ("Cost per item",),
    "charge_tax": ("Charge tax", "Variant Taxable"),
    "tax_code": ("Tax code", "Variant Tax Code"),
    "inventory_qty": ("Inventory quantity", "Variant Inventory Qty"),
    "inventory_tracker": (
        "Inventory tracker",
        "Track quantity",
        "Variant Inventory Tracker",
    ),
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
    "image_position": ("Image position", "Image Position"),
    "image_alt": ("Image alt text", "Image Alt Text"),
    "variant_image": ("Variant image URL", "Variant Image"),
    "gift_card": ("Gift card", "Gift Card"),
    "seo_title": ("SEO title", "SEO Title"),
    "seo_description": ("SEO description", "SEO Description"),
    "unit_price_total_measure": ("Unit price total measure",),
    "unit_price_total_measure_unit": ("Unit price total measure unit",),
    "unit_price_base_measure": ("Unit price base measure",),
    "unit_price_base_measure_unit": ("Unit price base measure unit",),
}

_COLUMNS: dict[str, str] = {
    heading.lower(): column
    for column, headings in _HEADINGS.items()
    for heading in headings
}

#: Columns that distinguish a Shopify product export from a generic supplier
#: sheet or another shop system's export.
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

_OPTION = re.compile(r"option(\d{1,2}) (name|value|linked to)")

_MARKET_PREFIXES = (
    "price / ",
    "compare-at price / ",
    "included / ",
    "status / ",
)
_GOOGLE_SHOPPING = "google shopping / "
_METAFIELD_MARKERS = ("product.metafields.", "variant.metafields.")


@dataclass
class Headings:
    """Where each column of a Shopify product file is."""

    places: dict[str, int] = field(default_factory=dict)
    #: ``(name_place, value_place)`` of each option, in option order.
    options: list[tuple[int, int]] = field(default_factory=list)
    #: Market-specific price or inclusion columns (not imported, listed).
    markets: list[int] = field(default_factory=list)
    #: Metafield columns (not imported, listed).
    metafields: list[int] = field(default_factory=list)
    #: Google Shopping columns (not imported, listed when filled).
    google_shopping: list[int] = field(default_factory=list)
    #: Any other unrecognised columns.
    unknown: list[int] = field(default_factory=list)


def read_headings(keys: Sequence[str]) -> Headings:
    """Classify the lowercased headings *keys* of a Shopify product CSV."""
    found = Headings()
    options: dict[int, dict[str, int]] = {}
    for place, key in enumerate(keys):
        if not key:
            continue
        if key in _COLUMNS:
            found.places[_COLUMNS[key]] = place
            continue
        if match := _OPTION.fullmatch(key):
            number = int(match[1])
            part = match[2]
            if part in ("name", "value"):
                options.setdefault(number, {})[part] = place
            continue
        if key.startswith(_MARKET_PREFIXES):
            found.markets.append(place)
            continue
        if any(marker in key for marker in _METAFIELD_MARKERS):
            found.metafields.append(place)
            continue
        if key.startswith(_GOOGLE_SHOPPING):
            found.google_shopping.append(place)
            continue
        found.unknown.append(place)
    found.options = [
        (parts["name"], parts["value"])
        for _number, parts in sorted(options.items())
        if {"name", "value"} <= parts.keys()
    ]
    return found


def is_export(keys: Iterable[str]) -> bool:
    """Whether the lowercased headings *keys* are a Shopify product export."""
    key_list = list(keys)
    found = read_headings(key_list)
    if "handle" not in found.places:
        return False
    distinctive = len(found.places.keys() & _ITS_OWN) + len(found.options)
    return distinctive >= 2 or ("url handle" in key_list and distinctive >= 1)


def known(keys: Iterable[str]) -> int:
    """How many of *keys* are recognised Shopify headings."""
    found = read_headings(list(keys))
    return (
        len(found.places)
        + 2 * len(found.options)
        + len(found.markets)
        + len(found.metafields)
        + len(found.google_shopping)
    )
