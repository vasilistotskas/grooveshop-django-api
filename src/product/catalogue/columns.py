"""The columns of a catalogue file, once: the export writes them, the import
reads them and the instructions explain them.

A key is English and never changes. A text the store writes per language has a
column for each, ``<key>_<language>``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.conf import settings
from django.utils.translation import gettext, gettext_noop
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from measurement.measures import Weight

from product.catalogue import cells
from product.catalogue.cells import CellKind
from product.catalogue.rows import Row, translated

#: Changes when a file written before can no longer be read the same way.
CONTRACT_VERSION = 1

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Column:
    key: str
    title: StrOrPromise
    help: StrOrPromise
    kind: CellKind
    value: Callable[[Row], Any]
    #: The code of the language it is written in, for a text.
    language: str = ""
    #: Only for the OWNER (``product.manage_cost_price``).
    owner_only: bool = False

    def heading(self) -> str:
        """The title in the active language, with the column's own."""
        if not self.language:
            return str(self.title)
        return gettext("%(title)s (%(language)s)") % {
            "title": self.title,
            "language": gettext(dict(settings.LANGUAGES)[self.language]),
        }


def _per_language(
    key: str,
    title: StrOrPromise,
    help_text: StrOrPromise,
    value: Callable[[Row, str], Any],
    kind: CellKind = cells.TEXT,
) -> Iterator[Column]:
    for code, _label in settings.LANGUAGES:
        yield Column(
            f"{key}_{code}",
            title,
            help_text,
            kind,
            lambda row, code=code: value(row, code),
            language=code,
        )


def _text(field: str) -> Callable[[Row, str], str]:
    return lambda row, language: translated(row.product, field, language)


def price_with_vat(net: Decimal, rate: Decimal) -> Decimal:
    """What a price without VAT is with it, to the cent."""
    return (net * (100 + rate) / 100).quantize(_CENT, rounding=ROUND_HALF_UP)


def _weight_kg(row: Row) -> float:
    weight = row.product.weight
    # django-stubs reads a MeasurementField as its float column.
    assert isinstance(weight, Weight)
    return float(weight.kg)


COLUMNS: tuple[Column, ...] = (
    Column(
        "sku",
        _("SKU"),
        _("Your own code of the product. No two products have the same."),
        cells.CODE,
        lambda row: row.product.sku,
    ),
    Column(
        "external_reference",
        _("External reference"),
        _("The product's code in another system, if it has one."),
        cells.CODE,
        lambda row: row.product.external_reference,
    ),
    *_per_language(
        "name",
        _("Name"),
        _("The name shoppers see."),
        _text("name"),
    ),
    Column(
        "slug",
        _("Slug"),
        _("The product's name in the address of its page."),
        cells.TEXT,
        lambda row: row.product.slug,
    ),
    *_per_language(
        "description",
        _("Description"),
        _("The product page's text, in HTML."),
        _text("description"),
    ),
    Column(
        "price",
        _("Price without VAT"),
        _("Without VAT and before the discount."),
        cells.MONEY,
        lambda row: row.product.price.amount,
    ),
    Column(
        "price_gross",
        _("Price with VAT"),
        _("With VAT and before the discount. It follows from the price."),
        cells.MONEY,
        lambda row: price_with_vat(
            row.product.price.amount, row.product.vat.value
        ),
    ),
    Column(
        "discount_percent",
        _("Discount Percent"),
        _("From 0 to 100."),
        cells.NUMBER,
        lambda row: row.product.discount_percent,
    ),
    Column(
        "vat",
        _("VAT"),
        _("The VAT rate, for example 24. The Lists sheet has your rates."),
        cells.NUMBER,
        lambda row: row.product.vat.value,
    ),
    Column(
        "cost_price",
        _("Cost price"),
        _("What one unit costs you, without VAT."),
        cells.MONEY,
        lambda row: (
            row.product.cost_price.amount
            if row.product.cost_price is not None
            else None
        ),
        owner_only=True,
    ),
    Column(
        "stock",
        _("Stock"),
        _("How many you have now."),
        cells.WHOLE,
        lambda row: row.product.stock,
    ),
    Column(
        "stock_exported",
        _("Stock at the export"),
        _(
            "The stock when this file was made. Leave this column as it is. "
            "A stock you do not change keeps the sales since then. One you "
            "change is set to your number, whatever was sold since."
        ),
        cells.WHOLE,
        lambda row: row.product.stock,
    ),
    Column(
        "low_stock_threshold",
        _("Low Stock Threshold"),
        _("The stock at which you are told that it runs low. 0 for never."),
        cells.WHOLE,
        lambda row: row.product.low_stock_threshold,
    ),
    Column(
        "active",
        _("Active"),
        _("1 when the product is in the store, 0 when it is hidden."),
        cells.FLAG,
        lambda row: row.product.active,
    ),
    Column(
        "category",
        _("Category"),
        _(
            r"The whole path, from the top: Home > Kitchen. Write \> for a > "
            "that is part of a name. #12 is the category with that number: "
            "use it when two have the same path."
        ),
        cells.PATH,
        lambda row: row.category,
    ),
    Column(
        "brand",
        _("Brand"),
        _("The brand's name, in capitals or not."),
        cells.NAME_OR_NUMBER,
        lambda row: row.brand,
    ),
    Column(
        "attributes",
        _("Attributes"),
        _(
            "Each attribute with its values: Colour: Red | Blue; Size: M. "
            "An import changes only the attributes the cell names. "
            r"Write \ before a : ; | or \ that is part of a name."
        ),
        cells.ATTRIBUTES,
        lambda row: row.attributes,
    ),
    Column(
        "variant_group",
        _("Variant Group"),
        _(
            "The number of the group the product shares with its other "
            "variations, for example #12. For a new group write any name, "
            "the same in the row of each variation."
        ),
        cells.NAME_OR_NUMBER,
        lambda row: row.variant_group,
    ),
    *_per_language(
        "variant_group_name",
        _("Variant group name"),
        _("The title of that group, which shoppers see."),
        lambda row, language: row.group_name(language),
    ),
    Column(
        "tags",
        _("Tags"),
        _(
            "All the tags of the product, with | between them. Write "
            r"\| for a | that is part of a tag."
        ),
        cells.NAMES,
        lambda row: row.tags,
    ),
    Column(
        "images",
        _("Images"),
        _("The addresses of the pictures, with | between them, main first."),
        cells.ITEMS,
        lambda row: [image.image.url for image in row.images if image.image],
    ),
    *_per_language(
        "image_alt",
        _("Alt Text"),
        _(
            "What each picture shows, with | between them, in the order of "
            "the pictures."
        ),
        lambda row, language: [
            translated(image, "alt_text", language)
            for image in row.images
            if image.image
        ],
        cells.ITEMS,
    ),
    *_per_language(
        "highlights",
        _("Highlights"),
        _(
            "Short selling points for Google Shopping, with | between them. "
            "They keep the same order in every language."
        ),
        lambda row, language: [
            translated(highlight, "text", language)
            for highlight in row.highlights
        ],
        cells.ITEMS,
    ),
    *_per_language(
        "feed_title",
        _("Feed title"),
        _("The title in Google Shopping, when it is not the name."),
        _text("feed_title"),
    ),
    *_per_language(
        "seo_title",
        _("Seo Title"),
        _("The title search engines show."),
        _text("seo_title"),
    ),
    *_per_language(
        "seo_description",
        _("Seo Description"),
        _("The text search engines show under the title."),
        _text("seo_description"),
    ),
    *_per_language(
        "seo_keywords",
        _("Seo Keywords"),
        _("With a comma between them."),
        _text("seo_keywords"),
    ),
    Column(
        "gtin",
        _("GTIN"),
        _("The number under the barcode (EAN, UPC or ISBN)."),
        cells.CODE,
        lambda row: row.product.gtin,
    ),
    Column(
        "mpn",
        _("MPN"),
        _("The manufacturer's own part number."),
        cells.CODE,
        lambda row: row.product.mpn,
    ),
    Column(
        "no_identifiers",
        _("Without GTIN and MPN"),
        _("1 when the product has neither number, otherwise 0."),
        cells.FLAG,
        lambda row: row.product.has_no_identifiers,
    ),
    Column(
        "weight_kg",
        _("Weight (kg)"),
        _("In kilograms, for example 0.25. 0 when it is not known."),
        cells.MEASURE,
        _weight_kg,
    ),
    *(
        Column(
            f"{side}_cm",
            title,
            _("Of the packed product, in centimetres."),
            cells.MEASURE,
            lambda row, side=side: (
                float(size.cm)
                if (size := getattr(row.product, side)) is not None
                else None
            ),
        )
        for side, title in (
            ("length", _("Length (cm)")),
            ("width", _("Width (cm)")),
            ("height", _("Height (cm)")),
        )
    ),
    Column(
        "net_quantity",
        _("Net quantity"),
        _(
            "What the pack holds, for the price per kilogram or litre: 750 "
            "for a bottle of 750 ml. Empty for a product sold by the piece."
        ),
        cells.NUMBER,
        lambda row: row.product.net_quantity,
    ),
    Column(
        "net_quantity_unit",
        _("Unit of the net quantity"),
        # The codes are what the cell holds, whatever the language.
        _("One of g, kg, ml, l, m, m2, m3, wash, piece."),
        cells.UNIT,
        lambda row: row.product.net_quantity_unit,
    ),
)

#: What a file does not hold, as its instructions say it.
NOT_IN_THE_FILE = (
    gettext_noop("Related products"),
    gettext_noop("Loyalty points"),
    gettext_noop("Views, likes and reviews"),
    gettext_noop("Wholesale prices"),
    gettext_noop("The manufacturer and the safety information"),
    gettext_noop("Price-drop alerts"),
)


def columns(*, with_cost_price: bool) -> list[Column]:
    return [
        column for column in COLUMNS if with_cost_price or not column.owner_only
    ]
