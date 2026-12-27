"""What only the whole file shows: the variable products that the variations
take from, and what has to be asked before a row can be read."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from typing import Any
from urllib.parse import unquote

from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from product.catalogue.adapted import UNKNOWN, UNTAXED, lost_in
from product.catalogue.checked import Problem
from product.catalogue.reading import Table
from product.catalogue.woocommerce import values
from product.catalogue.woocommerce.headings import Headings, read_headings

VARIABLE, VARIATION, SIMPLE = "variable", "variation", "simple"

#: Why a product of WooCommerce is none here, by its type.
_NO_PRODUCT: dict[str, StrOrPromise] = {
    "grouped": _(
        "It only groups other products, and has no price or stock of its own."
    ),
    "external": _("It is sold on another site."),
    "downloadable": _("It is a file to download, and your store sends goods."),
    "virtual": _("It is a service, and your store sends goods."),
}
_NO_VARIATIONS = _(
    "None of its variations is in the file, and they are what is sold."
)
_NONE_IMPORTED = _(
    "None of its variations can be imported. Each has its reason in its row."
)

#: The tax of a row by its class (``class:reduced-rate``); the standard one has
#: no name.
CLASS = "class:"

#: The columns your store has no place for, with what says nothing in each.
_NOT_TAKEN = {
    "featured": "0",
    "backorders": "0",
    "sold_individually": "0",
    "reviews_allowed": "1",
    "purchase_note": "",
    "shipping_class": "",
    "upsells": "",
    "cross_sells": "",
    "position": "0",
    "customs_code": "",
    "customs_country": "",
    "customs_description": "",
}


@dataclass
class Record:
    """The cells of one row that are not empty."""

    cells: dict[str, str]
    #: Each attribute's name and values; none for a variation of any value.
    attributes: list[tuple[str, list[str]]]
    #: The cells whose value a spreadsheet lost.
    lost: Sequence[Problem] = ()

    def __getitem__(self, column: str) -> str:
        return self.cells.get(column, "")

    @property
    def types(self) -> list[str]:
        return [each.lower() for each in values.listed(self["type"])]

    @property
    def kind(self) -> str:
        """``VARIABLE``, ``VARIATION``, ``SIMPLE`` or ``""`` for what is no
        product here."""
        types = self.types or [SIMPLE]
        if len(types) == 1 and types[0] in (VARIABLE, VARIATION, SIMPLE):
            return types[0]
        return ""

    @property
    def why_not(self) -> StrOrPromise:
        for each, why in _NO_PRODUCT.items():
            if each in self.types:
                return why
        return _('Your store has no products of the type "%(type)s".') % {
            "type": self["type"]
        }

    @property
    def names(self) -> list[str]:
        """How ``Parent`` names it: by its code, or by its number."""
        return [
            *filter(None, [self["sku"]]),
            *([f"id:{self['id']}"] if self["id"] else []),
        ]


@dataclass
class Gathered:
    headings: Headings
    #: The headings as the file has them.
    written: Sequence[str]
    #: The variable products, by each of their names.
    parents: dict[str, Record] = field(default_factory=dict)
    #: What ``Parent`` says to the attributes its variations differ by.
    _chosen_by: dict[str, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    #: How many products have each tax, each attribute, and something in each
    #: column that is not taken over.
    taxes: Counter[str] = field(default_factory=Counter)
    attributes: Counter[str] = field(default_factory=Counter)
    not_taken: Counter[int] = field(default_factory=Counter)
    has_brands: bool = False
    #: What ``Parent`` says on the variations that are no products here.
    _left_out_of: set[str] = field(default_factory=set)

    def record(self, line: Sequence[Any]) -> Record:
        def cell(place: int) -> str:
            return values.text(line[place]) if place < len(line) else ""

        attributes: dict[str, list[str]] = {}
        for name, given in self.headings.attributes:
            if called := values.name(cell(name)):
                attributes.setdefault(called, []).extend(
                    values.listed(cell(given))
                )
        return Record(
            {
                column: found
                for column, place in self.headings.places.items()
                if (found := cell(place))
            },
            list(attributes.items()),
            lost_in(
                {
                    self.written[place]: line[place]
                    for place in self._read
                    if place < len(line)
                    # A date here is what the cell says.
                    and not (
                        place in self._dates and isinstance(line[place], date)
                    )
                }
            ),
        )

    @cached_property
    def _read(self) -> list[int]:
        """The places of the columns that are taken over."""
        return [
            *(
                place
                for column, place in self.headings.places.items()
                if column not in _NOT_TAKEN
            ),
            *(place for pair in self.headings.attributes for place in pair),
        ]

    @cached_property
    def _dates(self) -> set[int]:
        places = self.headings.places
        return {places[each] for each in values.DATES if each in places}

    @property
    def questions(self) -> dict[str, Any]:
        return {
            "taxes": sorted(self.taxes.items()),
            "attributes": [] if self.has_brands else sorted(self.attributes),
        }

    def parent_of(self, row: Record) -> Record | None:
        return self.parents.get(row["parent"])

    def chosen_by(self, parent: Record) -> set[str]:
        """The attributes that tell the variations of *parent* apart."""
        found = (self._chosen_by.get(name, set()) for name in parent.names)
        return set().union(*found)

    def why_not(self, row: Record) -> StrOrPromise:
        """Why *row* is not imported; empty for one that is."""
        if not row.kind:
            return row.why_not
        if row.kind == VARIABLE and self._chosen_by.keys().isdisjoint(
            row.names
        ):
            return (
                _NO_VARIATIONS
                if self._left_out_of.isdisjoint(row.names)
                else _NONE_IMPORTED
            )
        return ""

    def tax_of(self, row: Record) -> str:
        """The tax of a product, or of the variable product it takes it
        from."""
        parent = self.parent_of(row)
        status = row["tax_status"] or (parent["tax_status"] if parent else "")
        if status in ("none", "shipping"):
            return UNTAXED
        given = row["tax_class"]
        if row.kind == VARIATION and given == "parent":
            if parent is None:
                return UNKNOWN
            given = parent["tax_class"]
        if "tax_class" not in self.headings.places:
            return UNKNOWN
        return CLASS + ("" if given == "standard" else unquote(given))

    def _add(self, row: Record, line: Sequence[Any]) -> None:
        self.has_brands |= bool(row["brands"])
        self.attributes.update(name for name, _values in row.attributes)
        for column, nothing in _NOT_TAKEN.items():
            if row[column] not in ("", nothing) and not (
                # A variation has none of its own.
                column == "reviews_allowed" and row.kind == VARIATION
            ):
                self.not_taken[self.headings.places[column]] += 1
        self.not_taken.update(
            place
            for place in (*self.headings.meta, *self.headings.unknown)
            if place < len(line) and values.text(line[place])
        )


def gather(table: Table) -> Gathered:
    found = Gathered(read_headings(table.keys), table.headings)
    sold: list[Record] = []
    for line in table.rows:
        row = found.record(line.cells)
        if not row.kind:
            if VARIATION in row.types:
                found._left_out_of.add(row["parent"])
            continue
        found._add(row, line.cells)
        if row.kind == VARIABLE:
            for name in row.names:
                found.parents[name] = row
            continue
        if row.kind == VARIATION:
            found._chosen_by[row["parent"]].update(
                name for name, _values in row.attributes
            )
        # Its tax can be that of a product further down.
        sold.append(
            Record(
                {
                    column: row[column]
                    for column in ("type", "parent", "tax_status", "tax_class")
                },
                [],
            )
        )
    found.taxes.update(found.tax_of(row) for row in sold)
    return found
