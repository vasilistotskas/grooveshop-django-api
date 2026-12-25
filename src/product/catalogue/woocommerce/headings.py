"""The columns of WooCommerce's export by their headings, which it writes in
the language of who exports.

A heading that the Greek translation does not have is in English in a Greek
file, so each column is found by either name.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

#: Column to its headings, English and Greek (translate.wordpress.org, the
#: releases from 6.0 to 11.4).
_HEADINGS: dict[str, tuple[str, ...]] = {
    "id": ("ID",),
    "type": ("Type", "Τύπος"),
    "sku": ("SKU", "Κωδικός προϊόντος"),
    "gtin": ("GTIN, UPC, EAN, or ISBN", "GTIN, UPC, EAN, ή ISBN"),
    "mpn": ("MPN",),
    "name": ("Name", "Όνομα"),
    "published": ("Published", "Δημοσιευμένο"),
    "featured": ("Is featured?", "Είναι προτεινόμενο;"),
    "visibility": ("Visibility in catalog", "Ορατότητα στον κατάλογο"),
    "short_description": ("Short description", "Σύντομη περιγραφή"),
    "description": ("Description", "Περιγραφή"),
    "sale_from": (
        "Date sale price starts",
        "Ημερομηνία έναρξης εκπτωτικής τιμής",
    ),
    "sale_to": ("Date sale price ends", "Ημερομηνία λήξης εκπτωτικής τιμής"),
    "tax_status": ("Tax status", "Κατάσταση φόρου"),
    "tax_class": ("Tax class", "Κατηγορία φόρου"),
    "in_stock": ("In stock?", "Σε απόθεμα;"),
    "stock": ("Stock", "Απόθεμα"),
    "low_stock": ("Low stock amount", "Χαμηλή ποσότητα αποθέματος"),
    "backorders": ("Backorders allowed?", "Να επιτρέπονται λίστες αναμονής;"),
    "sold_individually": ("Sold individually?", "Μεμονωμένη πώληση;"),
    "reviews_allowed": (
        "Allow customer reviews?",
        "Να επιτρέπονται αξιολογήσεις πελάτη;",
    ),
    "purchase_note": ("Purchase note", "Σημείωση αγοράς"),
    "sale_price": ("Sale price", "Τιμή προσφοράς"),
    "regular_price": ("Regular price", "Κανονική τιμή"),
    "categories": ("Categories", "Κατηγορίες"),
    "tags": ("Tags", "Ετικέτες"),
    "shipping_class": (
        "Shipping class",
        "Κλάση αποστολής",
        "Κατηγορία αποστολής",
    ),
    "images": ("Images", "Εικόνες"),
    "download_limit": ("Download limit", "Όριο μεταφόρτωσης"),
    "download_expiry": ("Download expiry days", "Ημέρες λήξης μεταφόρτωσης"),
    "parent": ("Parent", "Γονέας"),
    "grouped": ("Grouped products", "Ομαδοποιημένα προϊόντα"),
    "upsells": ("Upsells", "Αύξηση πωλήσεων"),
    "cross_sells": ("Cross-sells", "Προϊόντα παράλληλης πώλησης"),
    "external_url": ("External URL", "Εξωτερικό URL"),
    "button_text": ("Button text", "Κείμενο κουμπιού"),
    "position": ("Position", "Θέση"),
    "customs_code": ("Commodity code (HS code)",),
    "customs_country": ("Country of origin",),
    "customs_description": ("Customs description",),
    "cost": ("Cost of goods",),
    "brands": ("Brands", "Μάρκες"),
}
_COLUMNS = {
    heading.lower(): column
    for column, headings in _HEADINGS.items()
    for heading in headings
}

#: Headings that only WooCommerce writes: a supplier's file can have a type, a
#: code and a name too.
_ITS_OWN = frozenset(
    {
        "published",
        "featured",
        "visibility",
        "sale_from",
        "sale_to",
        "tax_status",
        "tax_class",
        "in_stock",
        "backorders",
        "sold_individually",
        "reviews_allowed",
        "purchase_note",
        "sale_price",
        "regular_price",
    }
)

#: Kilograms and centimetres in one of each unit, by its label.
_WEIGHTS = {
    "kg": Decimal(1),
    "κ.": Decimal(1),
    "g": Decimal("0.001"),
    "γρ.": Decimal("0.001"),
    "lbs": Decimal("0.45359237"),
    "oz": Decimal("0.028349523125"),
}
_LENGTHS = {
    "cm": Decimal(1),
    "m": Decimal(100),
    "mm": Decimal("0.1"),
    "in": Decimal("2.54"),
    "yd": Decimal("91.44"),
}
#: A measure's heading to its column, with the unit in brackets.
_MEASURES = {
    "weight": "weight",
    "βάρος": "weight",
    "length": "length",
    "μήκος": "length",
    "width": "width",
    "πλάτος": "width",
    "height": "height",
    "ύψος": "height",
}
_MEASURE = re.compile(r"(\S+) \(([^()]+)\)")

#: The columns of an attribute, each with its number.
_ATTRIBUTES = (
    ("name", re.compile(r"attribute (\d{1,4}) name|όνομα ιδιότητας (\d{1,4})")),
    (
        "values",
        re.compile(
            r"attribute (\d{1,4}) value\(s\)|τιμή\(ές\) ιδιότητας (\d{1,4})"
        ),
    ),
    (
        "other",
        re.compile(
            r"attribute (\d{1,4}) (?:visible|global|default)"
            r"|ιδιότητα (\d{1,4}) (?:ορατή|καθολική|προεπιλεγμένη)"
        ),
    ),
)
_DOWNLOAD = re.compile(
    r"download \d{1,4} (?:id|name|url)|(?:λήψη|μεταφόρτωση) \d{1,4} (?:id|ονόματος|url)"
)
#: A field of another plugin, whose name only that plugin explains.
_META = "meta: "


@dataclass
class Headings:
    """Where each column of a file is."""

    places: dict[str, int] = field(default_factory=dict)
    #: What one of the file's units is in ours, for each measure.
    units: dict[str, Decimal] = field(default_factory=dict)
    #: (the place of the name, that of the values) of each attribute.
    attributes: list[tuple[int, int]] = field(default_factory=list)
    #: The fields of other plugins.
    meta: list[int] = field(default_factory=list)
    unknown: list[int] = field(default_factory=list)


def _number(match: re.Match[str]) -> int:
    return int(next(filter(None, match.groups())))


def read_headings(keys: Sequence[str]) -> Headings:
    """What the headings *keys*, in lower case, are."""
    found = Headings()
    attributes: dict[int, dict[str, int]] = {}
    for place, key in enumerate(keys):
        if not key or _DOWNLOAD.fullmatch(key):
            continue
        if key in _COLUMNS:
            found.places[_COLUMNS[key]] = place
            continue
        if key.startswith(_META):
            found.meta.append(place)
            continue
        if (measure := _MEASURE.fullmatch(key)) and (
            column := _MEASURES.get(measure[1])
        ):
            units = _WEIGHTS if column == "weight" else _LENGTHS
            if (unit := units.get(measure[2])) is not None:
                found.places[column] = place
                found.units[column] = unit
                continue
        for part, pattern in _ATTRIBUTES:
            if match := pattern.fullmatch(key):
                attributes.setdefault(_number(match), {})[part] = place
                break
        else:
            found.unknown.append(place)
    found.attributes = [
        (parts["name"], parts["values"])
        for _number_of, parts in sorted(attributes.items())
        if {"name", "values"} <= parts.keys()
    ]
    return found


def is_export(keys: Iterable[str]) -> bool:
    """Whether the headings *keys*, in lower case, are of WooCommerce's
    export: without ``Type`` nobody can tell a variation from a product."""
    columns = {_COLUMNS[key] for key in keys if key in _COLUMNS}
    return (
        "type" in columns
        and not columns.isdisjoint(("id", "sku"))
        and len(columns & _ITS_OWN) > 1
    )


def known(keys: Iterable[str]) -> int:
    """How many of *keys* are headings of its export."""
    return sum(key in _COLUMNS for key in keys)
