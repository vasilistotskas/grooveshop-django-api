"""What only the whole of Shopify's product file shows: what the first row of
a product says for all its rows, its pictures, how many variants it has, and
what has to be asked before a row can be read."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from product.catalogue.adapted import UNKNOWN, UNTAXED, lost_in, text
from product.catalogue.checked import Problem
from product.catalogue.reading import Table
from product.catalogue.shopify import values
from product.catalogue.shopify.headings import Headings, read_headings

#: The tax of a row that Shopify charges tax on, beside ``UNTAXED``.
TAXED = "taxed"

#: What each variant has of its own; a row without any of it only has one more
#: picture of the product.
_OF_A_VARIANT = frozenset(
    {
        "sku",
        "barcode",
        "price",
        "compare_at_price",
        "cost",
        "inventory_qty",
        "weight",
        "length",
        "width",
        "height",
        "variant_image",
    }
)
#: What stands beside those, and makes no variant of a row.
_BESIDE_A_VARIANT = frozenset(
    {"charge_tax", "inventory_tracker", "requires_shipping", "dimension_unit"}
)

#: The columns your store has no place for, with what says nothing in each.
_NOT_TAKEN = {
    "product_category": "",
    "tax_code": "",
    "inventory_policy": "deny",
    "fulfillment_service": "manual",
}
#: The columns of a price per unit.
PER_UNIT = (
    "unit_price_total",
    "unit_price_total_unit",
    "unit_price_base",
    "unit_price_base_unit",
)

_GIFT_CARD = _("It is a gift card, not a product.")
_NOT_SHIPPED = _(
    "Shopify does not ship it: it is a file or a service, and your store "
    "sends goods."
)


@dataclass
class Record:
    """The cells of one row that are not empty."""

    #: As the file has them: a number of an XLSX is one still.
    cells: dict[str, Any]
    #: The name and the value of each option, ``""`` for one that is empty.
    options: list[tuple[str, str]]
    #: The errors of the cells a spreadsheet lost: those of a variant, and
    #: those that are of all the rows of the product.
    lost_of_variant: list[Problem]
    lost_of_product: list[Problem]

    def __getitem__(self, column: str) -> str:
        return text(self.cells.get(column))

    @property
    def is_variant(self) -> bool:
        return (
            any(value for _name, value in self.options)
            or bool(self.lost_of_variant)
            or not _OF_A_VARIANT.isdisjoint(self.cells)
        )


@dataclass
class Product:
    """The rows of one handle."""

    #: The first of them, which alone has what all the variants share.
    first: Record
    #: The rows that are variants, and those of them that are taken over.
    variants: int = 0
    taken: int = 0
    lost: list[Problem] = field(default_factory=list)
    #: (its place, the address, its text) of each picture.
    _pictures: list[tuple[int, str, str]] = field(default_factory=list)

    @property
    def is_group(self) -> bool:
        """Whether its variants are products of one variant group. A product
        without options has one that Shopify calls ``Default Title``."""
        values_of_first = [
            value for _name, value in self.first.options if value
        ]
        return self.variants > 1 or (
            bool(values_of_first)
            and [each.lower() for each in values_of_first] != ["default title"]
        )

    def add_picture(self, row: Record) -> None:
        if address := row["image_src"]:
            place = row["image_position"]
            self._pictures.append(
                (
                    int(place) if place.isdecimal() else len(self._pictures),
                    address,
                    row["image_alt"],
                )
            )

    def pictures(self) -> dict[str, str]:
        """The text of each of its pictures by its address, in their order."""
        found: dict[str, str] = {}
        for _place, address, alt in sorted(
            self._pictures, key=lambda each: each[0]
        ):
            found[address] = found.get(address) or alt
        return found

    def why_not(self, row: Record) -> StrOrPromise:
        """Why the variant *row* is not imported; empty for one that is."""
        if values.is_true(self.first["gift_card"]):
            return _GIFT_CARD
        if values.is_false(row["requires_shipping"]):
            return _NOT_SHIPPED
        return ""


@dataclass
class Gathered:
    headings: Headings
    #: The headings as the file has them.
    written: Sequence[str]
    #: The products by their handle.
    products: dict[str, Product] = field(default_factory=dict)
    #: How many variants have each tax, and how many rows something in each
    #: column that is not taken over.
    taxes: Counter[str] = field(default_factory=Counter)
    not_taken: Counter[int] = field(default_factory=Counter)

    @property
    def questions(self) -> dict[str, Any]:
        return {"taxes": sorted(self.taxes.items()), "attributes": []}

    def record(self, line: Sequence[Any]) -> Record:
        def cell(place: int) -> Any:
            return line[place] if place < len(line) else None

        def lost(places: Sequence[int]) -> list[Problem]:
            return lost_in(
                {self.written[place]: cell(place) for place in places}
            )

        of_product, of_variant = self._read
        return Record(
            {
                column: cell(place)
                for column, place in self.headings.places.items()
                if text(cell(place))
            },
            [
                (text(cell(name)), text(cell(value)))
                for name, value in self.headings.options
            ],
            lost(of_variant),
            lost(of_product),
        )

    @cached_property
    def _read(self) -> tuple[list[int], list[int]]:
        """The places of the columns that are taken over: those that are of
        all the rows of a product, and those of a variant."""
        found: tuple[list[int], list[int]] = ([], [])
        for column, place in self.headings.places.items():
            if column not in _NOT_TAKEN and column not in PER_UNIT:
                found[column in _OF_A_VARIANT | _BESIDE_A_VARIANT].append(place)
        for name, value in self.headings.options:
            found[0].append(name)
            found[1].append(value)
        return found

    def tax_of(self, row: Record) -> str:
        given = row["charge_tax"]
        if values.is_true(given):
            return TAXED
        return UNTAXED if values.is_false(given) else UNKNOWN

    def starts_in(self, product: Product) -> bool:
        """Whether the file has the first row of *product*, where Shopify
        writes its title: a file cut in parts can start after it."""
        return "title" not in self.headings.places or bool(
            product.first["title"]
        )

    def _add(self, row: Record, line: Sequence[Any]) -> None:
        handle = row["handle"]
        is_first = handle not in self.products
        product = self.products.setdefault(handle, Product(row))
        product.add_picture(row)
        product.lost += row.lost_of_product
        is_variant = is_first or row.is_variant
        product.variants += is_variant
        if product.why_not(row):
            return
        if is_variant:
            product.taken += 1
            self.taxes[self.tax_of(row)] += 1
        places = self.headings.places
        self.not_taken.update(
            places[column]
            for column, nothing in _NOT_TAKEN.items()
            if row[column].lower() not in ("", nothing)
        )
        self.not_taken.update(
            place
            for place in (
                *(places[each] for each in PER_UNIT if each in places),
                *self.headings.markets,
                *self.headings.metafields,
                *self.headings.unknown,
            )
            if place < len(line) and text(line[place])
        )


def gather(table: Table) -> Gathered:
    found = Gathered(read_headings(table.keys), table.headings)
    for line in table.rows:
        row = found.record(line.cells)
        if row["handle"]:
            found._add(row, line.cells)
    return found
