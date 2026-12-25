"""The rows of WooCommerce's export as rows of our columns, with what is lost
on the way said on each."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.formats import date_format, number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.utils.rich_text_images import media_name
from product.catalogue import cells
from product.catalogue.checked import Problem
from product.catalogue.columns import price_with_vat
from product.catalogue.reading import Line, Table
from product.catalogue.woocommerce import values
from product.catalogue.woocommerce.gathered import (
    VARIABLE,
    VARIATION,
    Gathered,
    Record,
    record,
)
from product.models.product import Product
from product.validators import validate_gtin
from vat.models import Vat

_CENT = Decimal("0.01")
_PICTURE = re.compile(
    r"""<img\b[^>]*?\ssrc=["']?((?:https?:)?//([^/"'\s>]+)[^"'\s>]*)""",
    re.IGNORECASE,
)
#: How many names a sentence on the page has.
_NAMED = 10


@dataclass(frozen=True)
class Answers:
    """What the file does not say, and who uploaded it did."""

    prices_with_vat: bool
    #: ``Gathered.tax_of`` to the VAT rate.
    vat: dict[str, str]
    #: The language of the texts.
    language: str
    #: The attribute that is the brand; ``""`` for none.
    brand_attribute: str


def _path(cell: str) -> list[str]:
    return [part for each in cell.split(">") if (part := cells.tidy(each))]


def _named(names: Sequence[str]) -> str:
    shown = ", ".join(f'"{name}"' for name in names[:_NAMED])
    return f"{shown}, …" if len(names) > _NAMED else shown


class _Row:
    """One product, as the cells of our columns."""

    def __init__(
        self,
        row: Record,
        gathered: Gathered,
        answers: Answers,
        now: datetime,
    ) -> None:
        self.row = row
        self._file = gathered
        self._answers = answers
        self._now = now
        self._is_variation = row.kind == VARIATION
        self.parent = gathered.parent_of(row) if self._is_variation else None
        self.told: list[Problem] = []
        #: Out of stock, and nobody counts it there.
        self.is_sold_out = False

    def warn(self, column: str, why: StrOrPromise) -> None:
        self.told.append(Problem(column, str(why), blocks=False))

    def shared(self, column: str) -> str:
        """The row's own cell, else that of its variable product."""
        return self.row[column] or (self.parent[column] if self.parent else "")

    # -- what it is ------------------------------------------------------

    def reference(self) -> str | None:
        return f"woo:{self.row['id']}" if self.row["id"] else None

    def group(self) -> str | None:
        """What ties the variations of one product."""
        if not self._is_variation:
            return None
        if self.parent is None:
            self.warn(
                "variant_group",
                _(
                    "Its variable product is not in the file, so what all the "
                    "variations share is missing: texts, category, brand and "
                    "pictures."
                ),
            )
            return self.row["parent"] or None
        return (
            f"woo:{self.parent['id']}"
            if self.parent["id"]
            else self.parent["sku"]
        )

    def group_name(self) -> str | None:
        return values.name(self.parent["name"]) if self.parent else None

    def active(self) -> str | None:
        """Hidden when it is not published. One that is follows the choice of
        the upload, and stays as it is when your store has it."""
        if any(
            each["published"] not in ("", "1", "1.0")
            for each in (self.row, self.parent)
            if each is not None
        ):
            return "0"
        if self.shared("visibility") not in ("", "visible"):
            self.warn(
                "active",
                _(
                    "WooCommerce does not show it in all its lists. Your store "
                    "shows a product both in the lists and in the search, or "
                    "hides it."
                ),
            )
        return None

    # -- texts -----------------------------------------------------------

    def name(self) -> str | None:
        if own := values.name(self.row["name"]):
            return own
        if self.parent is None:
            return None
        chosen = [
            each for _name, given in self.row.attributes for each in given
        ]
        shared = values.name(self.parent["name"])
        return f"{shared} - {', '.join(chosen)}" if chosen else shared

    def description(self) -> str | None:
        parts: list[str] = []
        for each in (self.row, self.parent):
            if each is not None and not parts:
                parts = [
                    part
                    for column in ("short_description", "description")
                    if (part := each[column])
                ]
        if not parts:
            return None
        html, codes, lost = values.description(parts)
        column = f"description_{self._answers.language}"
        if codes:
            self.warn(
                column,
                _(
                    "These parts of the text are made by WordPress and are "
                    "left out: %(names)s."
                )
                % {"names": ", ".join(f"[{code}]" for code in codes)},
            )
        if lost:
            self.warn(
                column,
                _("This cannot be published and is left out: %(markup)s.")
                % {"markup": ", ".join(lost)},
            )
        sites = dict.fromkeys(
            match[2]
            for match in _PICTURE.finditer(html)
            if media_name(match[1]) is None
        )
        if sites:
            self.warn(
                column,
                _(
                    "The pictures in the text stay on %(sites)s, so they are "
                    "gone when that site closes."
                )
                % {"sites": ", ".join(sites)},
            )
        return html

    # -- money and stock -------------------------------------------------

    def vat(self) -> str | None:
        return self._answers.vat.get(self._file.tax_of(self.row))

    def price(self) -> Decimal | str | None:
        return values.number(self.row["regular_price"])

    def _sale_is_on(self) -> bool:
        dates = {}
        for column in ("sale_from", "sale_to"):
            cell = self.row[column]
            dates[column] = values.moment(cell) if cell else None
            if cell and dates[column] is None:
                self.warn(
                    "discount_percent",
                    _(
                        "The sale price is not taken over: its date %(date)s "
                        "cannot be read."
                    )
                    % {"date": cell},
                )
                return False
        starts, ends = dates["sale_from"], dates["sale_to"]
        if ends is not None and ends < self._now:
            return False
        if starts is not None and starts > self._now:
            self.warn(
                "discount_percent",
                _(
                    "The sale price is not taken over: it starts on %(date)s, "
                    "and a discount here has no dates."
                )
                % {"date": date_format(starts, "SHORT_DATE_FORMAT")},
            )
            return False
        if ends is not None:
            self.warn(
                "discount_percent",
                _(
                    "The sale ends on %(date)s in WooCommerce. A discount here "
                    "has no dates: take it off yourself then."
                )
                % {"date": date_format(ends, "SHORT_DATE_FORMAT")},
            )
        return True

    def discount(self) -> Decimal | None:
        """The percentage nearest to the sale price, while the sale is on."""
        regular = self.price()
        sale = values.number(self.row["sale_price"])
        if not isinstance(regular, Decimal) or regular <= 0:
            return None
        if sale is None:
            return Decimal(0)
        if not isinstance(sale, Decimal):
            self.warn(
                "discount_percent",
                _("The sale price is not taken over: %(why)s")
                % {"why": cells.NOT_A_NUMBER},
            )
            return Decimal(0)
        if not 0 <= sale < regular or not self._sale_is_on():
            return Decimal(0)
        percent = (100 * (regular - sale) / regular).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        if sale == 0:
            self.warn(
                "discount_percent",
                _("The sale price is 0, so shoppers get the product for free."),
            )
        self._say_what_is_shown(regular, sale, percent)
        return percent

    def _say_what_is_shown(
        self, regular: Decimal, sale: Decimal, percent: Decimal
    ) -> None:
        if (given := self.vat()) is None:
            return
        rate = Decimal(given)
        if self._answers.prices_with_vat:
            net, wanted = regular * 100 / (100 + rate), sale
        else:
            net, wanted = regular, price_with_vat(sale, rate)
        shown = Product(
            price=Money(
                net.quantize(_CENT, rounding=ROUND_HALF_UP),
                settings.DEFAULT_CURRENCY,
            ),
            discount_percent=percent,
            vat=Vat(value=rate),
        ).final_price.amount
        if shown != wanted.quantize(_CENT, rounding=ROUND_HALF_UP):
            self.warn(
                "discount_percent",
                _(
                    "The sale price with VAT was %(wanted)s. With a discount "
                    "of %(percent)s%% shoppers will see %(shown)s."
                )
                % {
                    "wanted": number_format(wanted, 2),
                    "percent": number_format(percent),
                    "shown": number_format(shown, 2),
                },
            )

    def cost(self) -> Decimal | str | None:
        """What it costs. One of its own is added to that of the variable
        product or stands in its place, and the file does not say which."""
        own = self.row["cost"]
        if own and self.parent is not None and self.parent["cost"]:
            self.warn(
                "cost_price",
                _(
                    "Both the variation and its product have a cost, and the "
                    "file does not say whether they add up. Write the cost "
                    "yourself."
                ),
            )
            return None
        return values.number(self.shared("cost"))

    def stock(self) -> Decimal | str | None:
        given = values.number(self.row["stock"])
        if self._is_variation and given in (None, "parent"):
            given = values.number(self.parent["stock"]) if self.parent else None
            if isinstance(given, Decimal) and given > 0:
                self.warn(
                    "stock",
                    _(
                        "WooCommerce counts %(stock)s for all the variations "
                        "together. Here each of them gets this number: share "
                        "it among them."
                    )
                    % {"stock": number_format(given)},
                )
        if isinstance(given, Decimal) and given < 0:
            self.warn(
                "stock",
                _("WooCommerce has %(stock)s. The stock here becomes 0.")
                % {"stock": number_format(given)},
            )
            return Decimal(0)
        if given is None and self.row["in_stock"] == "0":
            self.is_sold_out = True
        elif given is None:
            self.warn(
                "stock",
                _(
                    "WooCommerce does not count the stock of this product, and "
                    "your store always does. A new product starts with 0: "
                    "write how many you have."
                ),
            )
        return given

    # -- names of other rows ---------------------------------------------

    def _deepest(self, column: str, why: StrOrPromise) -> list[str]:
        """The first of the longest paths in a cell; the others are said."""
        paths = [
            path
            for each in values.listed(self.shared(column))
            if (path := _path(each))
        ]
        if not paths:
            return []
        chosen = max(paths, key=len)
        others = [
            " > ".join(path) for path in paths if chosen[: len(path)] != path
        ]
        if others:
            self.warn(
                {"categories": "category", "brands": "brand"}[column],
                why % {"names": _named(others)},
            )
        return chosen

    def category(self) -> Any:
        return cells.PATH.write(
            self._deepest(
                "categories",
                _("A product is in one category here. Left out: %(names)s."),
            )
        )

    def brand(self) -> Any:
        only_one = _("A product has one brand here. Left out: %(names)s.")
        if not self._answers.brand_attribute:
            path = self._deepest("brands", only_one)
            return cells.NAME_OR_NUMBER.write(path[-1]) if path else None
        found = dict(self.attributes_of_both()).get(
            self._answers.brand_attribute, []
        )
        if len(found) > 1:
            self.warn("brand", only_one % {"names": _named(found[1:])})
        return (
            cells.NAME_OR_NUMBER.write(cells.tidy(found[0])) if found else None
        )

    def attributes_of_both(self) -> list[tuple[str, list[str]]]:
        """Its own, and those its variable product has for all of them."""
        found = list(self.row.attributes)
        if self.parent is not None:
            chosen_by = self._file.chosen_by(self.parent)
            found += [
                (name, given)
                for name, given in self.parent.attributes
                if name not in chosen_by
            ]
        return found

    def attributes(self) -> Any:
        given = [
            each
            for each in self.attributes_of_both()
            if each[0] != self._answers.brand_attribute
        ]
        if self._is_variation and (
            open_ones := [name for name, chosen in given if not chosen]
        ):
            self.warn(
                "attributes",
                _(
                    "In WooCommerce the shopper chooses %(names)s at the order. "
                    "Here each choice is a product of its own."
                )
                % {"names": _named(open_ones)},
            )
        return cells.ATTRIBUTES.write([each for each in given if each[1]])

    def tags(self) -> Any:
        return cells.NAMES.write(values.listed(self.shared("tags")))

    # -- the rest --------------------------------------------------------

    def images(self) -> Any:
        found = values.listed(self.shared("images"))
        most = settings.CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW
        if len(found) > most:
            self.warn(
                "images",
                _("It has %(count)d pictures. The first %(most)d are taken.")
                % {"count": len(found), "most": most},
            )
        return cells.ITEMS.write(found[:most])

    def gtin(self) -> str | None:
        given = self.row["gtin"]
        if not given:
            return None
        try:
            validate_gtin(given)
        except ValidationError as error:
            self.warn(
                "gtin",
                _("%(code)s is not taken over: %(why)s")
                % {"code": given, "why": " ".join(error.messages)},
            )
            return None
        return given

    def measure(self, side: str) -> Any:
        given = values.number(self.shared(side))
        if not isinstance(given, Decimal):
            return given
        return cells.MEASURE.write(given * self._file.headings.units[side])


def _columns(
    gathered: Gathered, answers: Answers
) -> dict[str, Callable[[_Row], Any]]:
    """Our columns that the file has something for, and how each is read."""
    language = answers.language
    price = "price_gross" if answers.prices_with_vat else "price"
    found: dict[str, tuple[bool, Callable[[_Row], Any]]] = {}
    has = gathered.headings.places.keys()

    def column(
        key: str, read: Callable[[_Row], Any], *needs_one_of: str
    ) -> None:
        found[key] = (not has.isdisjoint(needs_one_of), read)

    column("sku", lambda row: row.row["sku"] or None, "sku")
    column("external_reference", _Row.reference, "id")
    column(f"name_{language}", _Row.name, "name")
    column(
        f"description_{language}",
        _Row.description,
        "short_description",
        "description",
    )
    column(price, _Row.price, "regular_price")
    column("discount_percent", _Row.discount, "sale_price")
    column("vat", _Row.vat, "type")
    column("cost_price", _Row.cost, "cost")
    column("stock", _Row.stock, "stock")
    column(
        "low_stock_threshold",
        lambda row: values.number(row.shared("low_stock")),
        "low_stock",
    )
    column("active", _Row.active, "published", "visibility")
    column("category", _Row.category, "categories")
    column("variant_group", _Row.group, "parent")
    column(f"variant_group_name_{language}", _Row.group_name, "parent")
    column("tags", _Row.tags, "tags")
    column("images", _Row.images, "images")
    column("gtin", _Row.gtin, "gtin")
    column("mpn", lambda row: row.row["mpn"] or None, "mpn")
    for side, unit in (
        ("weight", "kg"),
        ("length", "cm"),
        ("width", "cm"),
        ("height", "cm"),
    ):
        column(f"{side}_{unit}", lambda row, side=side: row.measure(side), side)
    has_attributes = bool(gathered.headings.attributes)
    found["brand"] = (
        "brands" in has or bool(answers.brand_attribute),
        _Row.brand,
    )
    found["attributes"] = (has_attributes, _Row.attributes)
    return {key: read for key, (is_there, read) in found.items() if is_there}


def _called(row: Record) -> Iterator[str]:
    """What tells a row that is no product here, the best first."""
    yield row["sku"]
    yield f"woo:{row['id']}" if row["id"] else ""
    yield values.name(row["name"])
    yield row["type"]


def _heading(key: str) -> str:
    return f'"{key[:1].upper()}{key[1:]}"'


def _remarks(gathered: Gathered) -> Iterator[StrOrPromise]:
    """What there is to say of the file as a whole."""
    yield _("This is a product export of WooCommerce.")
    headings = gathered.headings
    groups = {id(parent) for parent in gathered.parents.values()}
    if groups:
        yield _(
            "Variable products that become variant groups: %(count)d. Each of "
            "their variations is a product."
        ) % {"count": len(groups)}
    counted = gathered.not_taken
    others = {*headings.meta, *headings.unknown}
    if found := sorted(counted.keys() - others):
        yield _(
            "Your store has no place for this, so it is not taken over: "
            "%(columns)s."
        ) % {
            "columns": ", ".join(
                f"{_heading(gathered.keys[place])} ({counted[place]})"
                for place in found
            )
        }
    if found := sorted(counted.keys() & others):
        shown = ", ".join(
            f"{_heading(gathered.keys[place])} ({counted[place]})"
            for place in found[:_NAMED]
        )
        yield _(
            "These columns are of other plugins and are not taken over: "
            "%(columns)s."
        ) % {"columns": f"{shown}, …" if len(found) > _NAMED else shown}


def adapted(
    table: Table, gathered: Gathered, answers: Answers, now: datetime
) -> Table:
    """The file *table* as one with our columns."""
    columns = _columns(gathered, answers)

    def rows() -> Iterator[Line]:
        for line in table.rows:
            row = record(gathered.headings, line.cells)
            if why := gathered.why_not(row):
                yield Line(
                    line.number,
                    (),
                    told=[Problem("", str(why), blocks=False)],
                    left_out=next(filter(None, _called(row))),
                )
            elif row.kind != VARIABLE:
                read = _Row(row, gathered, answers, now)
                found = [column(read) for column in columns.values()]
                yield Line(
                    line.number,
                    found,
                    told=read.told,
                    is_sold_out=read.is_sold_out,
                )

    return Table(
        keys=list(columns),
        rows=rows(),
        remarks=[*table.remarks, *_remarks(gathered)],
        only_fills=frozenset({"external_reference"}),
    )
