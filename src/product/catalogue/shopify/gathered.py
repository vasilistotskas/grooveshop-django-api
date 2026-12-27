"""What only the whole Shopify product file shows: rows grouped by handle,
product gallery pictures, variant groups, gift cards, and the tax questions
to ask before rows are adapted."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from product.catalogue.adapted import TAXED, UNKNOWN, UNTAXED
from product.catalogue.reading import Table
from product.catalogue.shopify.headings import Headings, read_headings

#: Variant-level columns whose presence on a follow-up row means it defines a
#: variant rather than an extra product picture.
_VARIANT_COLUMNS = (
    "sku",
    "price",
    "compare_at_price",
    "cost",
    "barcode",
    "weight",
    "inventory_qty",
    "variant_image",
    "length",
    "width",
    "height",
)

#: Built-in Shopify columns our store has no place for, with their
#: empty/default value that needs no remark.
_NOT_TAKEN: dict[str, frozenset[str]] = {
    "product_category": frozenset({""}),
    "tax_code": frozenset({""}),
    "inventory_policy": frozenset({"", "deny", "false"}),
    "fulfillment_service": frozenset({"", "manual"}),
    "requires_shipping": frozenset({"", "true", "1"}),
    "unit_price_total_measure": frozenset({""}),
    "unit_price_total_measure_unit": frozenset({""}),
    "unit_price_base_measure": frozenset({""}),
    "unit_price_base_measure_unit": frozenset({""}),
}

_DEFAULT_TITLE = "default title"
_TRUE_VALUES = frozenset({"true", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "0", "no"})


def cell_text(cell: Any) -> str:
    return "" if cell is None else str(cell).strip()


def is_true(value: str) -> bool:
    return value.lower() in _TRUE_VALUES


def is_false(value: str) -> bool:
    return value.lower() in _FALSE_VALUES


def _image_position(value: str) -> int | None:
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


@dataclass
class Record:
    """The non-empty cells of one CSV row, plus its raw option pairs."""

    cells: dict[str, str]
    #: ``(option_name, option_value)`` for each option column pair.
    options: list[tuple[str, str]]

    def __getitem__(self, column: str) -> str:
        return self.cells.get(column, "")


def record(headings: Headings, line: Sequence[Any]) -> Record:
    def cell(place: int) -> str:
        return cell_text(line[place]) if place < len(line) else ""

    options = [
        (cell(name_place), cell(value_place))
        for name_place, value_place in headings.options
    ]
    return Record(
        {
            column: found
            for column, place in headings.places.items()
            if (found := cell(place))
        },
        options,
    )


@dataclass(frozen=True)
class GalleryImage:
    url: str
    alt: str
    position: int | None
    order: int


@dataclass(frozen=True)
class VariantLine:
    number: int
    row: Record
    #: ``(option_name, option_value)`` for non-empty option values of this row.
    options: list[tuple[str, str]]


@dataclass
class HandleGroup:
    """All rows sharing one Shopify ``Handle``."""

    handle: str
    first_number: int
    product: Record
    option_names: list[str]
    variants: list[VariantLine] = field(default_factory=list)
    _raw_images: list[GalleryImage] = field(default_factory=list)

    @property
    def is_gift_card(self) -> bool:
        return is_true(self.product["gift_card"])

    @property
    def is_variant_group(self) -> bool:
        """A product whose only option is ``Default Title`` (or none) is one
        product; otherwise the group is a variant group."""
        if len(self.variants) > 1:
            return True
        if not self.variants:
            return False
        values = [val for _name, val in self.variants[0].options]
        if not values:
            return False
        return not (len(values) == 1 and values[0].lower() == _DEFAULT_TITLE)

    def gallery(self) -> list[tuple[str, str]]:
        """Product-level ``(url, alt)`` pairs ordered by ``Image position``,
        deduplicated by URL."""
        ordered = sorted(
            self._raw_images,
            key=lambda img: (
                img.position if img.position is not None else 10**9,
                img.order,
            ),
        )
        seen: dict[str, str] = {}
        for img in ordered:
            if img.url not in seen or not seen[img.url] and img.alt:
                seen[img.url] = img.alt
        return list(seen.items())


def _is_variant_row(row: Record) -> bool:
    if any(value for _name, value in row.options):
        return True
    return any(row[column] for column in _VARIANT_COLUMNS)


def _resolve_options(
    option_names: list[str], raw_options: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    resolved: list[tuple[str, str]] = []
    for index, (row_name, value) in enumerate(raw_options):
        if not value:
            continue
        name = (
            row_name
            or (option_names[index] if index < len(option_names) else "")
            or f"Option {index + 1}"
        )
        resolved.append((name, value))
    return resolved


@dataclass
class Gathered:
    headings: Headings
    keys: Sequence[str]
    groups: list[HandleGroup] = field(default_factory=list)
    #: Tax key to number of imported product/variant rows.
    taxes: Counter[str] = field(default_factory=Counter)
    #: Column place to number of non-empty rows for columns not imported.
    not_taken: Counter[int] = field(default_factory=Counter)

    def tax_of(self, row: Record) -> str:
        if "charge_tax" not in self.headings.places:
            return UNKNOWN
        given = row["charge_tax"]
        if is_true(given):
            return TAXED
        if is_false(given):
            return UNTAXED
        return UNKNOWN

    def _record_not_taken(self, row: Record, line: Sequence[Any]) -> None:
        for column, defaults in _NOT_TAKEN.items():
            if row[column].lower() not in defaults:
                self.not_taken[self.headings.places[column]] += 1
        extra_places = (
            *self.headings.markets,
            *self.headings.metafields,
            *self.headings.google_shopping,
            *self.headings.unknown,
        )
        self.not_taken.update(
            place
            for place in extra_places
            if place < len(line) and cell_text(line[place])
        )


def gather(table: Table) -> Gathered:
    """Read *table* once to group rows by handle and count taxes and ignored
    columns."""
    found = Gathered(read_headings(table.keys), table.keys)
    by_handle: dict[str, HandleGroup] = {}
    image_order = 0

    for line in table.rows:
        row = record(found.headings, line.cells)
        handle = row["handle"]
        group = by_handle.get(handle) if handle else None
        if group is None:
            option_names = [name for name, _value in row.options]
            group = HandleGroup(
                handle=handle,
                first_number=line.number,
                product=row,
                option_names=option_names,
            )
            found.groups.append(group)
            if handle:
                by_handle[handle] = group
            is_first = True
        else:
            for idx, (name, _value) in enumerate(row.options):
                if (
                    name
                    and idx < len(group.option_names)
                    and not group.option_names[idx]
                ):
                    group.option_names[idx] = name
            is_first = False

        if src := row["image_src"]:
            group._raw_images.append(
                GalleryImage(
                    url=src,
                    alt=row["image_alt"],
                    position=_image_position(row["image_position"]),
                    order=image_order,
                )
            )
            image_order += 1

        if not group.is_gift_card:
            found._record_not_taken(row, line.cells)

        if is_first or _is_variant_row(row):
            options = _resolve_options(group.option_names, row.options)
            group.variants.append(VariantLine(line.number, row, options))

    for group in found.groups:
        if group.is_gift_card or not group.handle:
            continue
        for variant in group.variants:
            found.taxes[found.tax_of(variant.row)] += 1

    return found
