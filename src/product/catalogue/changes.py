"""Making and changing a product by the columns of a catalogue file.

The one writer behind an import (and any other caller that knows what a
product was and what it should be): it locks the product, leaves alone what
someone changed meanwhile, saves only what changed, through ``Product.save``
and ``StockManager``, so the price records, the history, the stock log and
the alerts are those of an edit by hand. ``create_product`` makes a new one
the same way, hidden unless it is told otherwise.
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

from core.fields.plain_text import PlainTextField, normalize_plain_text
from core.fields.rich_text import RichTextField, stored_rich_text
from core.utils.i18n import store_language
from order.enum.stock_log_reason import StockLogReason
from order.inventory.stock import StockManager
from product.catalogue.cells import (
    CODE,
    CellError,
    CellKind,
    Stored,
    stored,
)
from product.catalogue.columns import COLUMNS
from product.catalogue.relations import (
    ATTRIBUTES,
    HIGHLIGHTS,
    RELATED,
    TAGS,
    Known,
    Relation,
    drop_empty_highlights,
)
from product.catalogue.rows import NOTHING_SHARED, Row
from product.models.product import Product
from product.models.translation import ProductTranslation
from tenant.staff_actors import StaffRef
from vat.models import Vat

#: Column to (what it was, what it should be).
type Changes = Mapping[str, tuple[Stored, Stored]]

STOCK = "stock"
#: One decision: a discount approved for one price is not one for another.
PRICE_COLUMNS = ("price", "discount_percent", "vat")
#: Columns that stand or fall together when someone changed one meanwhile.
#: The n-th highlight of a language is the n-th of every other.
_TOGETHER = (PRICE_COLUMNS, HIGHLIGHTS)


class ProductGone(Exception):
    """The product was deleted."""


class Saved(NamedTuple):
    """Which of the changes were made. One that someone made meanwhile is in
    neither: there was nothing to write."""

    wrote: list[str]
    #: The columns someone else's edit stood in the way of.
    left: list[str]
    #: Of what was written, the rows it names by their numbers, by column: one
    #: can have another name later.
    numbers: dict[str, Stored]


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

    def holds(self, product: Product, value: Any) -> bool:
        """Whether *product* has *value* already."""
        return self.of(product) == value

    def saved(self, value: Any) -> Any:
        """*value* as a save leaves it: a text loses what its field does not
        keep, so the same file read again changes nothing."""
        if not isinstance(value, str):
            return value
        if isinstance(self.model_field, RichTextField):
            value = stored_rich_text(value)
        elif isinstance(self.model_field, PlainTextField):
            value = normalize_plain_text(value)
        return self.kind.read(value)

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
TEXTS = {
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
            in TEXTS
        ):
            yield Field(
                column.key,
                column.kind,
                column.value,
                ProductTranslation._meta.get_field(name),
                _same,
                TEXTS[name],
                column.language,
            )


FIELDS: dict[str, Field] = {field.key: field for field in _fields()}


#: Only a new product is given one: a file never changes a SKU.
_SKU = Field(
    "sku",
    CODE,
    lambda row: row.product.sku,
    Product._meta.get_field("sku"),
    _same,
    False,
)
#: What a new product can be given of its own.
FIELDS_OF_NEW: dict[str, Field] = {"sku": _SKU, **FIELDS}


def now_of(spec: Field | Relation, product: Product, value: Any) -> Any:
    """What *product* has where *value* would go."""
    if isinstance(spec, Relation):
        return spec.of(product, value)
    return spec.of(product)


def beside_of(
    product: Product,
    changes: Changes,
    specs: Mapping[str, Field | Relation],
) -> dict[str, Stored]:
    """What *changes* leaves of the columns that stand or fall together, when
    it touches one of them: the rest of what is decided on."""
    return {
        key: spec.stored(now_of(spec, product, None))
        for key in beside_keys(changes)
        if (spec := specs[key])
    }


def beside_keys(changes: Changes) -> list[str]:
    """The columns that stand or fall with those of *changes* and are not
    among them."""
    return [
        key
        for columns in _TOGETHER
        if not changes.keys().isdisjoint(columns)
        for key in columns
        if key not in changes
    ]


def _was(spec: Field | Relation, product: Product, before: Stored) -> bool:
    """Whether *product* is still what it was. A name that is no longer in
    the store says that it is not."""
    try:
        return spec.holds(product, spec.value(before))
    except CellError:
        return False


def to_make(
    product: Product,
    changes: Changes,
    beside: Mapping[str, Stored],
    specs: Mapping[str, Field | Relation],
) -> tuple[dict[str, Any], list[str]]:
    """Of *changes*, the values to give *product*, and the columns someone
    else's edit stands in the way of."""
    meant = {
        key: specs[key].value(after)
        for key, (_before, after) in changes.items()
    }
    there = {
        key for key, value in meant.items() if specs[key].holds(product, value)
    }
    shown = {key: before for key, (before, _after) in changes.items()} | {
        key: beside[key] for key in beside_keys(changes)
    }
    in_the_way = {
        key
        for key, before in shown.items()
        if key not in there and not _was(specs[key], product, before)
    }
    for columns in _TOGETHER:
        if in_the_way.intersection(columns):
            in_the_way.update(columns)
    return (
        {
            key: value
            for key, value in meant.items()
            if key not in in_the_way and key not in there
        },
        sorted(in_the_way.intersection(changes)),
    )


def put(
    product: Product,
    values: Mapping[str, Any],
    specs: Mapping[str, Field | Relation] = FIELDS_OF_NEW,
) -> None:
    """Give *product* the *values* in memory and hold it to the model's own
    rules. Raises ``ValidationError``."""
    for key, value in values.items():
        specs[key].put(product, value)
    product.clean()


def _write_rows(
    product: Product,
    values: Mapping[str, Any],
    specs: Mapping[str, Field | Relation],
) -> None:
    """Write what *product* has in rows of their own."""
    for key, value in values.items():
        spec = specs[key]
        if isinstance(spec, Relation):
            spec.write(product, value)
        elif spec.key == f"name_{spec.language}" and not value:
            # Without a name it has no texts there (``Checker._names``).
            product.delete_translation(spec.language)
    if not values.keys().isdisjoint(HIGHLIGHTS):
        drop_empty_highlights(product)


@transaction.atomic
def create_product(
    values: Mapping[str, Stored],
    *,
    staff_id: int | None,
    reason: str,
    known: Known,
) -> Product:
    """A new product of the *values* of a row, hidden unless ``active`` says
    otherwise. Raises ``ValidationError``, and ``CellError`` for a name the
    store does not have."""
    specs = {**FIELDS_OF_NEW, **known.relations}
    given = {key: specs[key].value(value) for key, value in values.items()}
    product = Product(active=False)
    put(product, given, specs)
    # ``set_stock`` writes it, with the one log row of it.
    stock, product.stock = product.stock, 0
    # What its address is made from, when it is given none.
    product.set_current_language(store_language())
    product.changed_by_id = staff_id
    product._change_reason = reason
    product.save()
    _write_rows(product, given, specs)
    _set_stock(
        product,
        stock,
        staff_id=staff_id,
        reason=reason,
        stock_reason=StockLogReason.CATALOGUE_IMPORT,
    )
    return product


def _set_stock(
    product: Product,
    stock: int,
    *,
    staff_id: int | None,
    reason: str,
    stock_reason: StockLogReason,
) -> None:
    StockManager.set_stock(
        product.pk,
        stock,
        reason_code=stock_reason,
        reason=reason,
        performed_by=None if staff_id is None else StaffRef(staff_id),
    )


def locked(product_id: int | None) -> Product:
    """The product, locked until the transaction ends. Raises
    ``ProductGone``."""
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
    return product


@transaction.atomic
def save_changes(
    product_id: int,
    changes: Changes,
    *,
    beside: Mapping[str, Stored],
    staff_id: int | None,
    reason: str,
    known: Known,
) -> Saved:
    """Make *changes* on the product, but for the columns that are no longer
    what they were. A price, its discount and its VAT stand or fall together,
    and so do the highlights of every language, also with those of them that
    do not change: *beside* is the ``beside_of`` of when the changes were
    decided on.

    Raises ``ProductGone``, ``CellError`` for a name the store no longer has,
    and ``ValidationError`` when the product as it is now cannot take them."""
    product = locked(product_id)
    if not changes.keys().isdisjoint((TAGS, ATTRIBUTES)):
        # One that staff made since the names were read, and gave it.
        known.shared.follow([product])
    specs = {**FIELDS, **known.relations}
    values, left = to_make(product, changes, beside, specs)
    save_values(
        product,
        values,
        specs,
        staff_id=staff_id,
        reason=reason,
        stock_reason=StockLogReason.CATALOGUE_IMPORT,
    )
    return Saved(
        wrote=list(values),
        left=left,
        numbers={
            key: known.relations[key].numbered(value)
            for key, value in values.items()
            if key in RELATED
        },
    )


def save_values(
    product: Product,
    values: Mapping[str, Any],
    specs: Mapping[str, Field | Relation],
    *,
    staff_id: int | None,
    reason: str,
    stock_reason: StockLogReason,
) -> None:
    """Save *product*, which the caller has ``locked``, with the *values*
    that are not its own yet, and nothing when there are none. Raises
    ``ValidationError``."""
    if not values:
        return
    stock_now, was_on_sale = product.stock, product.is_purchasable
    put(product, values, specs)
    # The history row of the save copies the product: its stock changes with
    # ``set_stock``, which writes the one log row of it.
    stock, product.stock = product.stock, stock_now
    others = {key: value for key, value in values.items() if key != STOCK}
    # What a product is as it goes back on sale is news to shoppers against
    # what they saw last (``product.news``), so its stock is there before.
    returns = product.is_purchasable and not was_on_sale

    def move_stock() -> None:
        if STOCK in values:
            _set_stock(
                product,
                stock,
                staff_id=staff_id,
                reason=reason,
                stock_reason=stock_reason,
            )
            product.stock = stock

    # One that sells out has the new price while nobody can buy it: the price
    # record must not hold it as offered.
    stock_first = returns or stock == 0
    if stock_first:
        move_stock()
    if others:
        product.changed_by_id = staff_id
        product._change_reason = reason
        product.save(
            update_fields=[
                *(name for key in others for name in specs[key].saves),
                "changed_by_id",
                "updated_at",
            ]
        )
        _write_rows(product, others, specs)
    if not stock_first:
        move_stock()
