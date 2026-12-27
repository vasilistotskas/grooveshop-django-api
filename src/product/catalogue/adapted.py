"""What the adapters of other shop systems share: how a cell is read, what is
said of a product on its way here, and our columns by the headings of theirs."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from django.conf import settings
from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.utils.rich_text_images import media_name
from product.catalogue import cells
from product.catalogue.checked import Problem
from product.catalogue.columns import COLUMNS, price_with_vat
from product.enum.catalogue import CatalogueSource
from product.models.product import Product
from vat.models import Vat
lazy from product.catalogue.reading import Table

_CENT = Decimal("0.01")
_PICTURE = re.compile(
    r"""<img\b[^>]*?\ssrc=["']?((?:https?:)?//([^/"'\s>]+)[^"'\s>]*)""",
    re.IGNORECASE,
)
#: How many names a sentence on the page has.
_NAMED = 10

#: The tax of a row, as the answers name it: no tax, or a file that does not
#: say. What else there is, each shop system has its own.
UNTAXED, UNKNOWN = "untaxed", "unknown"

#: Kilograms and centimetres in one of each unit, by its label.
KILOGRAMS = {
    "kg": Decimal(1),
    "g": Decimal("0.001"),
    "lbs": Decimal("0.45359237"),
    "oz": Decimal("0.028349523125"),
}
CENTIMETRES = {
    "cm": Decimal(1),
    "m": Decimal(100),
    "mm": Decimal("0.1"),
    "in": Decimal("2.54"),
    "yd": Decimal("91.44"),
}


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

    @property
    def price(self) -> str:
        """Our column that the prices of the file are."""
        return "price_gross" if self.prices_with_vat else "price"


def text(cell: Any) -> str:
    """*cell* as the file has it. A formula without a result is empty, and
    ``lost_in`` says so."""
    return (
        ""
        if cell is None or cell is cells.FORMULA_WITHOUT_RESULT
        else str(cell).strip()
    )


def lost_in(given: Mapping[str, Any]) -> list[Problem]:
    """An error for each of the cells *given*, by their heading, whose value
    a spreadsheet lost: the row cannot be read without it."""
    return [
        Problem(heading, str(why), blocks=True)
        for heading, cell in given.items()
        if (why := cells.why_lost(cell)) is not None
    ]


def shortened(parts: Sequence[str]) -> str:
    """*parts* as a sentence lists them."""
    shown = ", ".join(parts[:_NAMED])
    return f"{shown}, …" if len(parts) > _NAMED else shown


def named(names: Sequence[str]) -> str:
    return shortened([f'"{name}"' for name in names])


def counted(
    headings: Sequence[str], places: Sequence[int], rows: Mapping[int, int]
) -> list[str]:
    """The columns at *places* as the file calls them, each with how many
    *rows* have something in it."""
    return [f'"{headings[place]}" ({rows[place]})' for place in places]


class Row:
    """A product of the file, on its way to be a row of ours. Each adapter
    reads the cells of its own."""

    def __init__(self, answers: Answers) -> None:
        self.answers = answers
        self.told: list[Problem] = []

    def warn(self, column: str, why: StrOrPromise) -> None:
        self.told.append(Problem(column, str(why), blocks=False))

    def say_of_text(self, html: str, lost: Sequence[str]) -> None:
        """What a description of *html* leaves behind: the markup *lost*, and
        pictures that stay where they are."""
        column = f"description_{self.answers.language}"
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

    def percent_off(
        self, regular: Decimal, sale: Decimal, vat: str | None
    ) -> Decimal:
        """The percentage nearest to the price *sale* below *regular*."""
        percent = (100 * (regular - sale) / regular).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        if sale == 0:
            self.warn(
                "discount_percent",
                _("The sale price is 0, so shoppers get the product for free."),
            )
        if vat is not None:
            self._say_what_is_shown(regular, sale, percent, Decimal(vat))
        return percent

    def _say_what_is_shown(
        self, regular: Decimal, sale: Decimal, percent: Decimal, rate: Decimal
    ) -> None:
        if self.answers.prices_with_vat:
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

    def first_pictures[T](self, found: Sequence[T]) -> Sequence[T]:
        """As many of the pictures *found* as a row may have."""
        most = settings.CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW
        if len(found) > most:
            self.warn(
                "images",
                _("It has %(count)d pictures. The first %(most)d are taken.")
                % {"count": len(found), "most": most},
            )
        return found[:most]


@dataclass
class Columns[R: Row]:
    """Our columns that a file has something for."""

    #: Their columns to the places they have in the file.
    places: Mapping[str, int]
    #: The headings as the file has them.
    headings: Sequence[str]
    #: How each of ours is read.
    read: dict[str, Callable[[R], Any]] = field(default_factory=dict)
    #: What a merchant who has only the file knows each of ours by: its
    #: heading there, else the title we give it.
    called: dict[str, str] = field(
        default_factory=lambda: {each.key: each.heading() for each in COLUMNS}
    )

    def put(
        self, key: str, read: Callable[[R], Any], place: int | None = None
    ) -> None:
        """Our column *key*; *place* is where the file has it, if it does."""
        self.read[key] = read
        if place is not None:
            self.called[key] = self.headings[place]

    def take(self, key: str, read: Callable[[R], Any], *theirs: str) -> None:
        """Our column *key*, if the file has one of *theirs*."""
        for each in theirs:
            if each in self.places:
                self.put(key, read, self.places[each])
                return

    def take_price(
        self, answers: Answers, read: Callable[[R], Any], theirs: str
    ) -> None:
        self.take(answers.price, read, theirs)
        # Whichever of the two something is said of, it is their one price.
        self.called |= dict.fromkeys(
            ("price", "price_gross"), self.called[answers.price]
        )


class Gathered(Protocol):
    """What only the whole of a file shows."""

    @property
    def questions(self) -> dict[str, Any]:
        """What the file does not say, for the form that asks."""


@dataclass(frozen=True)
class Adapter[G: Gathered]:
    """A file of another shop system, and how it becomes one of ours."""

    source: CatalogueSource
    #: Whether a file with these headings, in lower case, is one.
    is_export: Callable[[Sequence[str]], bool]
    gather: Callable[[Table], G]
    #: The rows of the file as ours, read again: a row can need another that
    #: comes after it.
    adapted: Callable[[Table, G, Answers], Table]
