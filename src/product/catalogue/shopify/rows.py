"""The rows of Shopify's product export as rows of our columns, with what is
lost on the way said on each."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from functools import cached_property
from typing import Any

from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from product.catalogue import cells
from product.catalogue.adapted import (
    CENTIMETRES,
    KILOGRAMS,
    UNTAXED,
    Adapter,
    Answers,
    Columns,
    Row,
    counted,
    shortened,
)
from product.catalogue.cells import CellError
from product.catalogue.changes import FIELDS
from product.catalogue.checked import Problem
from product.catalogue.pictures import ALT
from product.catalogue.reading import Line, Table
from product.catalogue.shopify import values
from product.catalogue.shopify.gathered import (
    PER_UNIT,
    Gathered,
    Product,
    Record,
    gather,
)
from product.catalogue.shopify.headings import is_export
from product.enum.catalogue import CatalogueSource

SKU, REFERENCE = "sku", "external_reference"

_NO_HANDLE = _("The row does not say which product it is of.")
_NO_START = _(
    "The first row of this product is not in the file. It has the name, the "
    "texts and the names of the options: keep all the rows of a product in one "
    "file."
)


#: What tells a product, in a row that says no more.
_CODES = (SKU, REFERENCE)


def reference(handle: str, chosen: list[str]) -> str:
    """How a product is known by its handle and the values of its options."""
    return "/".join([f"shopify:{handle}", *chosen])


class _Row(Row):
    """One variant, as the cells of our columns."""

    def __init__(
        self,
        row: Record,
        product: Product,
        gathered: Gathered,
        answers: Answers,
    ) -> None:
        super().__init__(answers)
        self.row = row
        self.product = product
        self._file = gathered
        self.told += [*product.lost, *row.lost_of_variant]

    # -- what it is ------------------------------------------------------

    @cached_property
    def options(self) -> list[tuple[str, str]]:
        """The options that tell it from the other variants. Their names are
        in the first row alone."""
        if not self.product.is_group:
            return []
        return [
            (own or shared, value)
            for (own, value), (shared, _value) in zip(
                self.row.options, self.product.first.options, strict=True
            )
            if value
        ]

    def say_what_has_no_name(self) -> None:
        for (_name_at, place), (name, _value), (own, value) in zip(
            self._file.headings.options,
            self.product.first.options,
            self.row.options,
            strict=True,
        ):
            if value and self.product.is_group and not (own or name):
                self.told.append(
                    Problem(
                        self._file.written[place],
                        str(
                            _(
                                "This option has no name. Shopify writes it in "
                                "the first row of the product."
                            )
                        ),
                        blocks=True,
                    )
                )

    def sku(self) -> str | None:
        return values.code(self.row["sku"]) or None

    def reference(self) -> str:
        return reference(
            self.row["handle"], [value for _name, value in self.options]
        )

    def group(self) -> str | None:
        """What ties the variants of one product."""
        if not self.product.is_group:
            return None
        return reference(self.row["handle"], [])

    def group_name(self) -> str | None:
        if not self.product.is_group:
            return None
        return cells.tidy(self.product.first["title"]) or None

    def active(self) -> str | None:
        """Hidden unless Shopify shows it. One that it does follows the choice
        of the upload, and stays as it is when your store has it."""
        first = self.product.first
        if first["status"].lower() not in ("", "active"):
            return "0"
        if first["published"] and not values.is_true(first["published"]):
            return "0"
        return None

    # -- texts -----------------------------------------------------------

    def name(self) -> str | None:
        title = cells.tidy(self.product.first["title"])
        chosen = [value for _name, value in self.options]
        if not title or not chosen:
            return title or None
        return f"{title} - {', '.join(chosen)}"

    def description(self) -> str | None:
        given = self.product.first["description"]
        if not given:
            return None
        html, lost = values.description(given)
        self.say_of_text(html, lost)
        return html

    def _fitting(self, column: str, given: str, most: int | None) -> str:
        """*given*, unless it is longer than the column holds."""
        if most is None or len(given) <= most:
            return given
        self.warn(
            column,
            _(
                "It is not taken over: it has %(count)d letters, and %(most)d "
                "fit here."
            )
            % {"count": len(given), "most": most},
        )
        return ""

    def for_search(self, column: str) -> str | None:
        """A text for the search engines."""
        ours = f"{column}_{self.answers.language}"
        most = FIELDS[ours].model_field.max_length
        given = cells.tidy(self.product.first[column])
        return self._fitting(ours, given, most) or None

    # -- money and stock -------------------------------------------------

    @cached_property
    def _tax(self) -> str:
        return self._file.tax_of(self.row)

    def vat(self) -> str | None:
        if self._tax == UNTAXED:
            self.warn(
                "vat",
                _(
                    "Shopify does not charge tax on this product. Check that "
                    "this VAT rate is the right one."
                ),
            )
        return self.answers.vat.get(self._tax)

    @cached_property
    def _prices(self) -> tuple[Any, Decimal | None]:
        """What it costs and what it cost before. Shopify writes 9.99 and no
        mark for thousands, so 1,250 is what a spreadsheet made of a number,
        and nobody can tell which."""
        now = self.row.cells.get("price")
        try:
            now = cells.MONEY.read(now)
        except CellError:
            # The check refuses it as it stands.
            return now, None
        try:
            before = cells.MONEY.read(self.row.cells.get("compare_at_price"))
        except CellError as error:
            self.told.append(
                Problem("discount_percent", str(error.why), blocks=True)
            )
            return now, None
        if now is None or before is None or not 0 <= now < before:
            return now, None
        return now, before

    def price(self) -> Any:
        now, before = self._prices
        return now if before is None else before

    def discount(self) -> Decimal | None:
        now, before = self._prices
        if not isinstance(now, Decimal):
            return None
        if before is None:
            return Decimal(0)
        return self.percent_off(before, now, self.answers.vat.get(self._tax))

    def stock(self) -> Any:
        if (
            "inventory_tracker" in self._file.headings.places
            and not (self.row["inventory_tracker"])
        ):
            self.warn(
                "stock",
                _(
                    "Shopify does not count the stock of this product, and "
                    "your store always does. A new product starts with 0: "
                    "write how many you have."
                ),
            )
            return None
        given = self.row.cells.get("inventory_qty")
        try:
            stock = cells.WHOLE.read(given)
        except CellError:
            return given
        if stock is None:
            self.warn(
                "stock",
                _(
                    "The file does not say how many there are. A new product "
                    "starts with 0: write how many you have."
                ),
            )
        elif stock < 0:
            self.warn(
                "stock",
                _("Shopify has %(stock)s. The stock here becomes 0.")
                % {"stock": number_format(stock)},
            )
            return 0
        return stock

    # -- names of other rows ---------------------------------------------

    def brand(self) -> Any:
        return cells.NAME_OR_NUMBER.write(
            cells.tidy(self.product.first["vendor"])
        )

    def category(self) -> Any:
        return cells.PATH.write([cells.tidy(self.product.first["type"])])

    def tags(self) -> Any:
        return cells.NAMES.write(values.tags(self.product.first["tags"]))

    def attributes(self) -> Any:
        return cells.ATTRIBUTES.write(
            [(name, [value]) for name, value in self.options if name]
        )

    # -- pictures --------------------------------------------------------

    @cached_property
    def _pictures(self) -> list[tuple[str, str]]:
        """Its own picture first, then those of the product."""
        shared = self.product.pictures()
        own = self.row["variant_image"]
        return list(
            self.first_pictures(
                [
                    *([(own, shared.pop(own, ""))] if own else []),
                    *shared.items(),
                ]
            )
        )

    def images(self) -> Any:
        return cells.ITEMS.write([address for address, _alt in self._pictures])

    def image_alt(self) -> Any:
        column = f"image_alt_{self.answers.language}"
        return cells.ITEMS.write(
            [
                self._fitting(column, cells.tidy(alt), ALT.max_length)
                for _address, alt in self._pictures
            ]
        )

    # -- codes and measures ----------------------------------------------

    @cached_property
    def _codes(self) -> tuple[str | None, str | None]:
        gtin, other = values.barcodes(self.row["barcode"])
        if other is not None:
            self.warn(
                "mpn",
                _("%(code)s is not a valid GTIN, so it was put in MPN.")
                % {"code": other},
            )
        return gtin, other

    def gtin(self) -> str | None:
        return self._codes[0]

    def mpn(self) -> str | None:
        return self._codes[1]

    def _measure(self, theirs: str, ours: str, unit: Decimal) -> Any:
        given = self.row.cells.get(theirs)
        try:
            number = cells.NUMBER.read(given)
        except CellError:
            return given
        if not number:
            # What Shopify writes when nobody gave one.
            return None
        # Its own mark for the decimals is the point.
        if "," in str(given) and cells.may_be_thousands(given):
            self.warn(ours, cells.read_as(number))
        return cells.MEASURE.write(number * unit)

    def weight(self) -> Any:
        return self._measure("weight", "weight_kg", KILOGRAMS["g"])

    @cached_property
    def _unit(self) -> Decimal | None:
        """What one of the unit of its sizes is in ours."""
        given = self.row["dimension_unit"]
        unit = CENTIMETRES.get(given.lower())
        if unit is None:
            self.warn(
                "length_cm",
                _(
                    'Its sizes are not taken over: "%(unit)s" is no unit of '
                    "length that is known here."
                )
                % {"unit": given}
                if given
                else _(
                    "Its sizes are not taken over: the file does not say "
                    "their unit."
                ),
            )
        return unit

    def size(self, side: str) -> Any:
        if not self.row[side] or self._unit is None:
            return None
        return self._measure(side, f"{side}_cm", self._unit)


def _columns(gathered: Gathered, answers: Answers) -> Columns[_Row]:
    language = answers.language
    places = gathered.headings.places
    found = Columns[_Row](places, gathered.written)
    found.take(SKU, _Row.sku, "sku")
    found.take(REFERENCE, _Row.reference, "handle")
    found.take(f"name_{language}", _Row.name, "title")
    found.take(f"description_{language}", _Row.description, "description")
    found.take_price(answers, _Row.price, "price")
    found.take("discount_percent", _Row.discount, "compare_at_price")
    found.put("vat", _Row.vat, places.get("charge_tax"))
    found.take("cost_price", lambda row: row.row.cells.get("cost"), "cost")
    found.take("stock", _Row.stock, "inventory_qty")
    found.take("active", _Row.active, "status", "published")
    found.take("category", _Row.category, "type")
    found.take("brand", _Row.brand, "vendor")
    if gathered.headings.options:
        found.take("variant_group", _Row.group, "handle")
        found.take(f"variant_group_name_{language}", _Row.group_name, "title")
        _name, value = gathered.headings.options[0]
        found.put("attributes", _Row.attributes, value)
    found.take("tags", _Row.tags, "tags")
    found.take("images", _Row.images, "image_src", "variant_image")
    found.take(f"image_alt_{language}", _Row.image_alt, "image_alt")
    for column in ("seo_title", "seo_description"):
        found.take(
            f"{column}_{language}",
            lambda row, column=column: row.for_search(column),
            column,
        )
    found.take("gtin", _Row.gtin, "barcode")
    found.take("mpn", _Row.mpn, "barcode")
    found.take("weight_kg", _Row.weight, "weight")
    for side in ("length", "width", "height"):
        found.take(f"{side}_cm", lambda row, side=side: row.size(side), side)
    return found


def _remarks(gathered: Gathered) -> Iterator[StrOrPromise]:
    """What there is to say of the file as a whole."""
    yield _("This is a product export of Shopify.")
    headings, rows = gathered.headings, gathered.not_taken
    if groups := sum(
        product.is_group and product.taken > 0
        for product in gathered.products.values()
    ):
        yield _(
            "Products with options that become variant groups: %(count)d. Each "
            "of their variants is a product."
        ) % {"count": groups}
    if "inventory_qty" not in headings.places:
        yield _(
            "The file does not say how many there are of a product: Shopify "
            "leaves that out for a shop with more than one location. New "
            "products start with 0."
        )

    per_unit = {
        place for column, place in headings.places.items() if column in PER_UNIT
    }
    others = (
        rows.keys() - {*headings.markets} - {*headings.metafields} - per_unit
    )
    for places, why in (
        (
            headings.markets,
            _("The prices of a market are not taken over: %(columns)s."),
        ),
        (
            per_unit,
            _(
                "The price per unit is not taken over: %(columns)s. Your store "
                "works it out from the net quantity of a product."
            ),
        ),
        (headings.metafields, _("Metafields are not taken over: %(columns)s.")),
        (
            others,
            _(
                "Your store has no place for this, so it is not taken over: "
                "%(columns)s."
            ),
        ),
    ):
        if found := sorted(rows.keys() & places):
            yield why % {
                "columns": shortened(counted(gathered.written, found, rows))
            }


def adapted(table: Table, gathered: Gathered, answers: Answers) -> Table:
    """The file *table* as one with our columns."""
    columns = _columns(gathered, answers)

    def refused(
        line: Line, why: StrOrPromise, read: _Row | None = None
    ) -> Line:
        """A row that says too little to be read, by its codes alone."""
        return Line(
            line.number,
            [
                columns.read[key](read) if read and key in _CODES else None
                for key in columns.read
            ],
            told=[Problem(REFERENCE, str(why), blocks=True)],
        )

    def rows() -> Iterator[Line]:
        begun: set[str] = set()
        for line in table.rows:
            row = gathered.record(line.cells)
            handle = row["handle"]
            if not handle:
                yield refused(line, _NO_HANDLE)
                continue
            product = gathered.products[handle]
            is_first = handle not in begun
            begun.add(handle)
            if not is_first and not row.is_variant:
                continue
            read = _Row(row, product, gathered, answers)
            if why := product.why_not(row):
                yield Line(
                    line.number,
                    (),
                    told=[Problem("", str(why), blocks=False)],
                    left_out=read.sku() or read.reference(),
                )
            elif not gathered.starts_in(product):
                yield refused(line, _NO_START, read)
            else:
                read.say_what_has_no_name()
                found = [column(read) for column in columns.read.values()]
                yield Line(line.number, found, told=read.told)

    return Table(
        keys=list(columns.read),
        rows=rows(),
        remarks=[*table.remarks, *_remarks(gathered)],
        only_fills=frozenset({REFERENCE}),
        called=columns.called,
    )


ADAPTER = Adapter(CatalogueSource.SHOPIFY, is_export, gather, adapted)
