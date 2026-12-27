"""The rows of Shopify's product export as rows of our columns, with what is
lost on the way said on each."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal
from typing import Any

from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from product.catalogue import adapted as shared
from product.catalogue import cells
from product.catalogue.adapted import UNTAXED, Answers
from product.catalogue.checked import Problem
from product.catalogue.reading import Line, Table
from product.catalogue.shopify import values
from product.catalogue.shopify.gathered import (
    Gathered,
    HandleGroup,
    VariantLine,
    is_false,
)

_GRAMS_TO_KG = Decimal("0.001")
_DIMENSION_UNITS: dict[str, Decimal] = {
    "": Decimal(1),
    "cm": Decimal(1),
    "in": Decimal("2.54"),
}


class _Row:
    """One Shopify product or variant, as the cells of our columns."""

    def __init__(
        self,
        group: HandleGroup,
        variant: VariantLine,
        gallery: list[tuple[str, str]],
        gathered: Gathered,
        answers: Answers,
    ) -> None:
        self.group = group
        self.product = group.product
        self.variant = variant
        self.row = variant.row
        self._gallery = gallery
        self._file = gathered
        self._answers = answers
        self.told: list[Problem] = []
        self._barcode_parsed: (
            tuple[str | None, str | None, str | None] | None
        ) = None
        self._images_resolved: list[tuple[str, str]] | None = None

    def warn(self, column: str, why: StrOrPromise) -> None:
        self.told.append(Problem(column, str(why), blocks=False))

    # -- identity --------------------------------------------------------

    def reference(self) -> str | None:
        if not self.group.handle:
            return None
        if not self.group.is_variant_group or not self.variant.options:
            return f"shopify:{self.group.handle}"
        suffix = "/".join(val for _name, val in self.variant.options)
        return f"shopify:{self.group.handle}/{suffix}"

    def group_code(self) -> str | None:
        if not self.group.is_variant_group:
            return None
        return f"shopify:{self.group.handle}"

    def group_name(self) -> str | None:
        if not self.group.is_variant_group:
            return None
        return shared.plain_name(self.product["title"]) or None

    def active(self) -> str | None:
        status = self.product["status"].lower()
        if status and status != "active":
            return "0"
        published = self.product["published"]
        if published and is_false(published):
            return "0"
        return None

    # -- texts -----------------------------------------------------------

    def name(self) -> str | None:
        title = shared.plain_name(self.product["title"])
        if not title:
            return None
        if not self.group.is_variant_group:
            return title
        chosen = [val for _name, val in self.variant.options]
        return f"{title} - {', '.join(chosen)}" if chosen else title

    def description(self) -> str | None:
        raw = self.product["description"]
        if not raw:
            return None
        html, lost = values.description(raw)
        column = f"description_{self._answers.language}"
        if warning := shared.warn_lost_markup(column, lost):
            self.told.append(warning)
        if warning := shared.warn_external_images(column, html):
            self.told.append(warning)
        return html

    def seo_title(self) -> str | None:
        return shared.plain_name(self.product["seo_title"]) or None

    def seo_description(self) -> str | None:
        return shared.plain_name(self.product["seo_description"]) or None

    # -- money and stock -------------------------------------------------

    def vat(self) -> str | None:
        tax = self._file.tax_of(self.row)
        if tax == UNTAXED:
            self.warn(
                "vat",
                _(
                    "Shopify does not charge tax on this product. Check that "
                    "this VAT rate is the right one."
                ),
            )
        return self._answers.vat.get(tax)

    def _prices(
        self,
    ) -> tuple[Decimal | str | None, Decimal | str | None]:
        return (
            shared.number(self.row["price"]),
            shared.number(self.row["compare_at_price"]),
        )

    def price(self) -> Decimal | str | None:
        sale, compare_at = self._prices()
        if (
            isinstance(sale, Decimal)
            and isinstance(compare_at, Decimal)
            and compare_at > sale >= 0
        ):
            return compare_at
        return sale

    def discount(self) -> Decimal | None:
        sale, compare_at = self._prices()
        if not isinstance(sale, Decimal):
            return None
        if compare_at is None:
            return Decimal(0)
        if not isinstance(compare_at, Decimal):
            self.warn(
                "discount_percent",
                _("The compare-at price is not taken over: %(why)s")
                % {"why": cells.NOT_A_NUMBER},
            )
            return Decimal(0)
        if not (compare_at > sale >= 0):
            return Decimal(0)
        percent = shared.discount_percent(compare_at, sale)
        if sale == 0:
            self.warn(
                "discount_percent",
                _("The sale price is 0, so shoppers get the product for free."),
            )
        if warning := shared.discount_rounding_warning(
            regular=compare_at,
            sale=sale,
            percent=percent,
            vat_rate=self._answers.vat.get(self._file.tax_of(self.row)),
            prices_with_vat=self._answers.prices_with_vat,
        ):
            self.told.append(warning)
        return percent

    def cost(self) -> Decimal | str | None:
        return shared.number(self.row["cost"])

    def stock(self) -> Decimal | str | None:
        given = shared.number(self.row["inventory_qty"])
        if isinstance(given, Decimal) and given < 0:
            self.warn(
                "stock",
                _("Shopify has %(stock)s. The stock here becomes 0.")
                % {"stock": number_format(given)},
            )
            return Decimal(0)
        if given is None:
            self.warn(
                "stock",
                _(
                    "Shopify does not count the stock of this product, and "
                    "your store always does. A new product starts with 0: "
                    "write how many you have."
                ),
            )
        return given

    # -- classification and attributes -----------------------------------

    def brand(self) -> Any:
        vendor = cells.tidy(self.product["vendor"])
        return cells.NAME_OR_NUMBER.write(vendor) if vendor else None

    def category(self) -> Any:
        product_type = cells.tidy(self.product["type"])
        return cells.PATH.write([product_type]) if product_type else None

    def tags(self) -> Any:
        return cells.NAMES.write(values.tags(self.product["tags"]))

    def attributes(self) -> Any:
        if not self.group.is_variant_group or not self.variant.options:
            return None
        return cells.ATTRIBUTES.write(
            [(name, [val]) for name, val in self.variant.options]
        )

    # -- pictures --------------------------------------------------------

    def _resolved_images(self) -> list[tuple[str, str]]:
        if self._images_resolved is not None:
            return self._images_resolved
        gallery_alts = dict(self._gallery)
        pairs: list[tuple[str, str]] = []
        variant_img = self.row["variant_image"]
        if variant_img:
            pairs.append((variant_img, gallery_alts.get(variant_img, "")))
        for url, alt in self._gallery:
            if url != variant_img:
                pairs.append((url, alt))
        kept, warning = shared.cap_images([url for url, _alt in pairs])
        if warning is not None:
            self.warn("images", warning)
        self._images_resolved = pairs[: len(kept)]
        return self._images_resolved

    def images(self) -> Any:
        pairs = self._resolved_images()
        return cells.ITEMS.write([url for url, _alt in pairs])

    def image_alt(self) -> Any:
        pairs = self._resolved_images()
        alts = [alt for _url, alt in pairs]
        if not any(alts):
            return None
        return cells.ITEMS.write(alts)

    # -- codes and measures ----------------------------------------------

    def _barcodes(self) -> tuple[str | None, str | None, str | None]:
        if self._barcode_parsed is None:
            self._barcode_parsed = values.barcodes(self.row["barcode"])
            if (warned := self._barcode_parsed[2]) is not None:
                self.warn(
                    "mpn",
                    _("%(code)s is not a valid GTIN, so it was put in MPN.")
                    % {"code": warned},
                )
        return self._barcode_parsed

    def gtin(self) -> str | None:
        return self._barcodes()[0]

    def mpn(self) -> str | None:
        return self._barcodes()[1]

    def weight(self) -> Any:
        given = shared.number(self.row["weight"])
        if not isinstance(given, Decimal):
            return given
        return cells.MEASURE.write(given * _GRAMS_TO_KG)

    def dimension(self, side: str) -> Any:
        given = shared.number(self.row[side])
        if not isinstance(given, Decimal):
            return given
        raw_unit = self.row["dimension_unit"].lower()
        factor = _DIMENSION_UNITS.get(raw_unit)
        if factor is None:
            self.warn(
                f"{side}_cm",
                _("The dimension unit %(unit)s is not recognised.")
                % {"unit": self.row["dimension_unit"]},
            )
            return None
        return cells.MEASURE.write(given * factor)


def _columns(
    gathered: Gathered, answers: Answers
) -> dict[str, Callable[[_Row], Any]]:
    """Our columns that the Shopify file has something for."""
    language = answers.language
    price = "price_gross" if answers.prices_with_vat else "price"
    found: dict[str, tuple[bool, Callable[[_Row], Any]]] = {}
    has = gathered.headings.places.keys()

    def column(
        key: str, read: Callable[[_Row], Any], *needs_one_of: str
    ) -> None:
        found[key] = (not has.isdisjoint(needs_one_of), read)

    column("sku", lambda row: row.row["sku"] or None, "sku")
    column("external_reference", _Row.reference, "handle")
    column(f"name_{language}", _Row.name, "title")
    column(f"description_{language}", _Row.description, "description")
    column(price, _Row.price, "price")
    column("discount_percent", _Row.discount, "compare_at_price")
    column("vat", _Row.vat, "handle")
    column("cost_price", _Row.cost, "cost")
    column("stock", _Row.stock, "inventory_qty")
    column("active", _Row.active, "status", "published")
    column("category", _Row.category, "type")
    column("brand", _Row.brand, "vendor")
    has_groups = any(
        group.is_variant_group and not group.is_gift_card
        for group in gathered.groups
    )
    found["variant_group"] = (has_groups, _Row.group_code)
    found[f"variant_group_name_{language}"] = (
        has_groups and "title" in has,
        _Row.group_name,
    )
    found["attributes"] = (
        bool(gathered.headings.options) and has_groups,
        _Row.attributes,
    )
    column("tags", _Row.tags, "tags")
    column("images", _Row.images, "image_src", "variant_image")
    column(f"image_alt_{language}", _Row.image_alt, "image_alt")
    column(f"seo_title_{language}", _Row.seo_title, "seo_title")
    column(
        f"seo_description_{language}",
        _Row.seo_description,
        "seo_description",
    )
    column("gtin", _Row.gtin, "barcode")
    column("mpn", _Row.mpn, "barcode")
    column("weight_kg", _Row.weight, "weight")
    for side in ("length", "width", "height"):
        column(
            f"{side}_cm",
            lambda row, side=side: row.dimension(side),
            side,
        )
    return {key: read for key, (is_there, read) in found.items() if is_there}


def _called(group: HandleGroup) -> str:
    """How a left-out gift card row is identified in the preview."""
    first = group.variants[0].row if group.variants else group.product
    for candidate in (
        first["sku"],
        f"shopify:{group.handle}" if group.handle else "",
        shared.plain_name(group.product["title"]),
    ):
        if candidate:
            return candidate
    return ""


def _column_list(gathered: Gathered, places: list[int]) -> str:
    shown = ", ".join(
        f"{shared.heading(gathered.keys[place])} ({gathered.not_taken[place]})"
        for place in places[: shared.NAMED_LIMIT]
    )
    return f"{shown}, …" if len(places) > shared.NAMED_LIMIT else shown


def _remarks(gathered: Gathered) -> Iterator[StrOrPromise]:
    """What there is to say of the Shopify file as a whole."""
    yield _("This is a product export of Shopify.")
    group_count = sum(
        1
        for group in gathered.groups
        if group.is_variant_group and not group.is_gift_card
    )
    if group_count:
        yield _(
            "Products with options that become variant groups: %(count)d. "
            "Each of their variants is a product."
        ) % {"count": group_count}
    headings = gathered.headings
    counted = gathered.not_taken
    markets = sorted(counted.keys() & set(headings.markets))
    if markets:
        yield _("Prices per market are not taken over: %(columns)s.") % {
            "columns": _column_list(gathered, markets)
        }
    metafields = sorted(counted.keys() & set(headings.metafields))
    if metafields:
        yield _("Metafields are not taken over: %(columns)s.") % {
            "columns": _column_list(gathered, metafields)
        }
    others = sorted(
        counted.keys() - set(headings.markets) - set(headings.metafields)
    )
    if others:
        yield _(
            "Your store has no place for this, so it is not taken over: "
            "%(columns)s."
        ) % {"columns": _column_list(gathered, others)}


def adapted(
    gathered: Gathered,
    answers: Answers,
    *,
    table_remarks: Sequence[StrOrPromise] = (),
) -> Table:
    """The grouped Shopify export *gathered* as a :class:`Table` with our
    columns."""
    columns = _columns(gathered, answers)

    def rows() -> Iterator[Line]:
        for group in gathered.groups:
            if not group.handle:
                yield Line(
                    group.first_number,
                    (),
                    told=[
                        Problem(
                            "external_reference",
                            str(_("This row has no URL handle.")),
                            blocks=True,
                        )
                    ],
                )
                continue
            if group.is_gift_card:
                yield Line(
                    group.first_number,
                    (),
                    told=[
                        Problem(
                            "",
                            str(_("It is a gift card, not a product.")),
                            blocks=False,
                        )
                    ],
                    left_out=_called(group),
                )
                continue
            gallery = group.gallery()
            for variant in group.variants:
                read = _Row(group, variant, gallery, gathered, answers)
                found = [column(read) for column in columns.values()]
                yield Line(variant.number, found, told=read.told)

    return Table(
        keys=list(columns),
        rows=rows(),
        remarks=[*table_remarks, *_remarks(gathered)],
        only_fills=frozenset({"external_reference"}),
    )
