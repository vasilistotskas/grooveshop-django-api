"""Shared building blocks for adapters that turn another shop system's export
into rows of our columns."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.conf import settings
from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from core.utils.rich_text_images import media_name
from product.catalogue import cells
from product.catalogue.checked import Problem
from product.catalogue.columns import price_with_vat
from product.models.product import Product
from vat.models import Vat

CENT = Decimal("0.01")

#: How many names a sentence on the import page lists before truncating.
NAMED_LIMIT = 10

#: Tax keys shared between adapters and the questions form.
CLASS = "class:"
TAXED = "taxed"
UNTAXED = "untaxed"
UNKNOWN = "unknown"

#: Kilograms and centimetres in one of each unit, by its label.
KILOGRAMS: dict[str, Decimal] = {
    "kg": Decimal(1),
    "g": Decimal("0.001"),
    "lbs": Decimal("0.45359237"),
    "oz": Decimal("0.028349523125"),
}
CENTIMETRES: dict[str, Decimal] = {
    "cm": Decimal(1),
    "m": Decimal(100),
    "mm": Decimal("0.1"),
    "in": Decimal("2.54"),
    "yd": Decimal("91.44"),
}

_PICTURE = re.compile(
    r"""<img\b[^>]*?\ssrc=["']?((?:https?:)?//([^/"'\s>]+)[^"'\s>]*)""",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Answers:
    """What another shop system's file does not say, and who uploaded it did."""

    prices_with_vat: bool
    #: Tax key to the VAT rate string.
    vat: dict[str, str]
    #: The language of the texts.
    language: str
    #: The attribute that is the brand; ``""`` for none.
    brand_attribute: str = ""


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


def named(names: Sequence[str]) -> str:
    shown = ", ".join(f'"{name}"' for name in names[:NAMED_LIMIT])
    return f"{shown}, …" if len(names) > NAMED_LIMIT else shown


def external_image_sites(html: str) -> list[str]:
    """External hostnames of ``<img>`` tags in *html*, in order of first use."""
    return list(
        dict.fromkeys(
            match[2]
            for match in _PICTURE.finditer(html)
            if media_name(match[1]) is None
        )
    )


def discount_percent(regular: Decimal, sale: Decimal) -> Decimal:
    """The percentage nearest to *sale* below *regular*, to two places."""
    return (100 * (regular - sale) / regular).quantize(
        CENT, rounding=ROUND_HALF_UP
    )


def discount_rounding_warning(
    *,
    regular: Decimal,
    sale: Decimal,
    percent: Decimal,
    vat_rate: str | None,
    prices_with_vat: bool,
) -> Problem | None:
    """A warning when our rounded percentage shows a different final price."""
    if vat_rate is None:
        return None
    rate = Decimal(vat_rate)
    if prices_with_vat:
        net, wanted = regular * 100 / (100 + rate), sale
    else:
        net, wanted = regular, price_with_vat(sale, rate)
    shown = Product(
        price=Money(
            net.quantize(CENT, rounding=ROUND_HALF_UP),
            settings.DEFAULT_CURRENCY,
        ),
        discount_percent=percent,
        vat=Vat(value=rate),
    ).final_price.amount
    if shown == wanted.quantize(CENT, rounding=ROUND_HALF_UP):
        return None
    return Problem(
        "discount_percent",
        str(
            _(
                "The sale price with VAT was %(wanted)s. With a discount "
                "of %(percent)s%% shoppers will see %(shown)s."
            )
            % {
                "wanted": number_format(wanted, 2),
                "percent": number_format(percent),
                "shown": number_format(shown, 2),
            }
        ),
        blocks=False,
    )


def warn_external_images(column: str, html: str) -> Problem | None:
    sites = external_image_sites(html)
    if not sites:
        return None
    return Problem(
        column,
        str(
            _(
                "The pictures in the text stay on %(sites)s, so they are "
                "gone when that site closes."
            )
            % {"sites": ", ".join(sites)}
        ),
        blocks=False,
    )


def warn_lost_markup(column: str, lost: Sequence[str]) -> Problem | None:
    if not lost:
        return None
    return Problem(
        column,
        str(
            _("This cannot be published and is left out: %(markup)s.")
            % {"markup": ", ".join(lost)}
        ),
        blocks=False,
    )


def cap_images(
    urls: Sequence[str],
) -> tuple[list[str], StrOrPromise | None]:
    """Keep at most ``CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW`` picture URLs."""
    most = settings.CATALOGUE_IMPORT_MAX_PICTURES_OF_ROW
    if len(urls) <= most:
        return list(urls), None
    return (
        list(urls[:most]),
        _("It has %(count)d pictures. The first %(most)d are taken.")
        % {"count": len(urls), "most": most},
    )
