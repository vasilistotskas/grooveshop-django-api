"""Changing a product by the columns of a catalogue file.

The one writer behind an import (and any other caller that knows what a
product was and what it should be): it locks the product, leaves alone what
someone changed meanwhile, saves only what changed, through ``Product.save``
and ``StockManager``, so the price records, the history, the stock log and
the alerts are those of an edit by hand.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NamedTuple

from django.conf import settings
from django.db import models, transaction
from djmoney.money import Money
from measurement.measures import Distance, Weight

from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from product.catalogue.cells import Cell, CellKind
from product.catalogue.columns import COLUMNS
from product.catalogue.rows import NOTHING_SHARED, Row
from product.models.product import Product
from product.models.translation import ProductTranslation
from tenant.staff_actors import StaffRef
from vat.models import Vat

#: A value as a cell holds it, so it can be kept in JSON and read back.
type Stored = str | int | None
#: Column to (what it was, what it should be).
type Changes = Mapping[str, tuple[Stored, Stored]]

STOCK = "stock"
#: One decision: a discount approved for one price is not one for another.
PRICE_COLUMNS = ("price", "discount_percent", "vat")


class ProductGone(Exception):
    """The product was deleted."""


class Saved(NamedTuple):
    """Which of the changes were made. One that someone made meanwhile is in
    neither: there was nothing to write."""

    wrote: list[str]
    #: The columns someone else's edit stood in the way of.
    left: list[str]


@dataclass(frozen=True)
class Field:
    """A column that can be written."""

    key: str
    kind: CellKind
    read: Callable[[Row], Any]
    #: The model field that validates it and that a save names.
    model_field: models.Field
    #: What the model holds for a value read from a cell.
    to_model: Callable[[Any], Any]
    clearable: bool
    language: str = ""

    def of(self, product: Product) -> Any:
        """The value of *product*, as reading its own file would give it."""
        return self.kind.read(
            self.kind.write(self.read(Row(product, NOTHING_SHARED)))
        )

    def stored(self, value: Any) -> Stored:
        return stored(self.kind.write(value))

    def value(self, kept: Stored) -> Any:
        return self.kind.read(kept)

    def put(self, product: Product, value: Any) -> None:
        name, value = self.model_field.name, self.to_model(value)
        if self.language:
            product.set_current_language(self.language)
        setattr(product, name, value)

    @property
    def saves(self) -> list[str]:
        """What ``Product.save(update_fields=...)`` names for it. A text is
        a row of its own, which parler saves with the product."""
        if self.language:
            return []
        if isinstance(self.model_field, models.ForeignKey):
            return [self.model_field.name]
        currency = f"{self.model_field.name}_currency"
        return [
            self.model_field.name,
            *([currency] if hasattr(Product, currency) else []),
        ]


def stored(cell: Cell) -> Stored:
    return str(cell) if isinstance(cell, Decimal | float) else cell


def _money(amount: Decimal | None) -> Money | None:
    return None if amount is None else Money(amount, settings.DEFAULT_CURRENCY)


def _vat(rate: Decimal) -> Vat:
    """The store's row of *rate*; the caller checked that there is one."""
    return Vat.objects.filter(value=rate).order_by("pk")[0]


def _length(value: Decimal | None) -> Distance | None:
    return None if value is None else Distance(cm=float(value))


def _same(value: Any) -> Any:
    return value


#: Key to (field of ``Product``, what it holds, whether it may be emptied).
_OWN: dict[str, tuple[str, Callable[[Any], Any], bool]] = {
    "external_reference": ("external_reference", _same, True),
    "slug": ("slug", _same, False),
    "price": ("price", _money, False),
    "discount_percent": ("discount_percent", _same, False),
    "vat": ("vat", _vat, False),
    "cost_price": ("cost_price", _money, True),
    STOCK: ("stock", _same, False),
    "low_stock_threshold": ("low_stock_threshold", _same, False),
    "active": ("active", _same, False),
    "gtin": ("gtin", _same, True),
    "mpn": ("mpn", _same, True),
    "no_identifiers": ("has_no_identifiers", _same, False),
    "weight_kg": ("weight", lambda value: Weight(kg=float(value)), False),
    "length_cm": ("length", _length, True),
    "width_cm": ("width", _length, True),
    "height_cm": ("height", _length, True),
}
#: Texts of ``ProductTranslation`` and whether each may be emptied.
_TEXTS = {
    "name": False,
    "description": True,
    "feed_title": True,
    "seo_title": True,
    "seo_description": True,
    "seo_keywords": True,
}


def _fields() -> Iterator[Field]:
    for column in COLUMNS:
        if column.key in _OWN:
            name, to_model, clearable = _OWN[column.key]
            yield Field(
                column.key,
                column.kind,
                column.value,
                Product._meta.get_field(name),
                to_model,
                clearable,
            )
        elif (
            column.language
            and (name := column.key.removesuffix(f"_{column.language}"))
            in _TEXTS
        ):
            yield Field(
                column.key,
                column.kind,
                column.value,
                ProductTranslation._meta.get_field(name),
                _same,
                _TEXTS[name],
                column.language,
            )


FIELDS: dict[str, Field] = {field.key: field for field in _fields()}


def prices_beside(product: Product, changes: Changes) -> dict[str, Stored]:
    """What *changes* leaves of the price, its discount and its VAT, when it
    touches one of them: the rest of what is decided on."""
    if changes.keys().isdisjoint(PRICE_COLUMNS):
        return {}
    return {
        key: FIELDS[key].stored(FIELDS[key].of(product))
        for key in PRICE_COLUMNS
        if key not in changes
    }


def _to_make(
    product: Product, changes: Changes, beside: Mapping[str, Stored]
) -> Saved:
    """Of *changes*, those to make on *product* and those someone else's
    edit stands in the way of."""
    shown = dict(changes)
    if not changes.keys().isdisjoint(PRICE_COLUMNS):
        shown |= {
            key: (beside[key], beside[key])
            for key in PRICE_COLUMNS
            if key not in changes
        }
    now = {key: FIELDS[key].of(product) for key in shown}
    in_the_way = {
        key
        for key, (before, after) in shown.items()
        if now[key] not in (FIELDS[key].value(before), FIELDS[key].value(after))
    }
    if in_the_way.intersection(PRICE_COLUMNS):
        in_the_way.update(PRICE_COLUMNS)
    return Saved(
        [
            key
            for key, (_before, after) in changes.items()
            if key not in in_the_way and now[key] != FIELDS[key].value(after)
        ],
        sorted(in_the_way.intersection(changes)),
    )


def put(product: Product, changes: Changes, keys: list[str]) -> None:
    """Make the changes of *keys* on *product* in memory and hold it to the
    model's own rules. Raises ``ValidationError``."""
    for key in keys:
        FIELDS[key].put(product, FIELDS[key].value(changes[key][1]))
    product.clean()


@transaction.atomic
def save_changes(
    product_id: int,
    changes: Changes,
    *,
    beside: Mapping[str, Stored],
    staff_id: int | None,
    reason: str,
) -> Saved:
    """Make *changes* on the product, but for the columns that are no longer
    what they were. A price, its discount and its VAT stand or fall together,
    also with those of them that do not change: *beside* is the
    ``prices_beside`` of when the changes were decided on.

    Raises ``ProductGone``, and ``ValidationError`` when the product as it is
    now cannot take them."""
    product = (
        Product.objects.exclude_deleted()
        .select_for_update(of=("self",))
        .select_related("vat")
        .prefetch_related("translations")
        .filter(pk=product_id)
        .first()
    )
    if product is None:
        raise ProductGone
    saved = _to_make(product, changes, beside)
    keys = saved.wrote
    if not keys:
        return saved
    stock_now, was_on_sale = product.stock, product.is_purchasable
    put(product, changes, keys)
    # The history row of the save copies the product: its stock changes with
    # ``set_stock``, which writes the one log row of it.
    stock, product.stock = product.stock, stock_now

    def move_stock() -> None:
        if STOCK in keys:
            StockManager.set_stock(
                product.pk,
                stock,
                reason_code=StockLogReason.CATALOGUE_IMPORT,
                reason=reason,
                performed_by=None if staff_id is None else StaffRef(staff_id),
            )

    # What a product is as it goes back on sale is news to shoppers against
    # what they saw last (``product.news``), so its stock is there before.
    returns = product.is_purchasable and not was_on_sale
    if returns:
        move_stock()
        product.stock = stock
    if any(key != STOCK for key in keys):
        product.changed_by_id = staff_id
        product._change_reason = reason
        fields = [
            name for key in keys if key != STOCK for name in FIELDS[key].saves
        ]
        product.save(update_fields=[*fields, "changed_by_id", "updated_at"])
    if not returns:
        move_stock()
    return saved
