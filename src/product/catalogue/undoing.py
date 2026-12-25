"""Taking an import back: what its undo would do, and doing it.

An undo is an import whose rows come from another import instead of a file
(``CatalogueImport.undoes``): ``product.catalogue.imports`` runs it, a chunk
at a time, and this module says what one row and one name are.

A value goes back only while the product still has what the import wrote. A
stock goes back by the difference, so what was sold since stays sold. A
product or a name the import made is removed for good when nothing uses it and
nobody touched it since; else the product is hidden and the name stays. The
preview and Apply ask the same functions, Apply with the row locked, so what
someone did in between counts.

The names go after the rows, when no row uses them any more.
"""

from __future__ import annotations

from collections.abc import (
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from itertools import batched
from typing import Any

from django.db import models
from django.db.models import Q
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from simple_history.utils import get_history_model_for_model

from builder.models import ReferenceKind
from builder.uses import DocumentUses, hold_documents
from order.enum.stock_log_reason import StockLogReason
from order.models.stock_log import StockLog
from product.catalogue import cells, making
from product.catalogue.cells import CellError, Stored
from product.catalogue.changes import (
    FIELDS,
    PRICE_COLUMNS,
    STOCK,
    TEXTS,
    Field,
    beside_keys,
    locked,
    now_of,
    save_values,
    to_make,
)
from product.catalogue.checked import Problem
from product.catalogue.columns import price_with_vat
from product.catalogue.pictures import IMAGES
from product.catalogue.pictures import KEYS as PICTURES
from product.catalogue.relations import (
    ATTRIBUTES,
    TAGS,
    Known,
    Relation,
)
from product.catalogue.undoing_names import (
    plan_names,
    source_of,
    texts_of,
)
from product.catalogue.undoing_pictures import (
    PicturesBack,
    pictures_from_before,
    put_pictures_back,
    untouched_of,
)
from product.catalogue.uses import in_use, used
from product.enum.catalogue import (
    CatalogueNameKind,
    CatalogueRowAction,
    CatalogueRowState,
)
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportRow,
    CatalogueImportRowQuerySet,
)
from product.models.product import Product
from product.news import untold
from vat.models import Vat

#: Rows looked at together.
CHUNK = 500

ACTIVE = "active"
_OF_A_PICTURE = "product.productimage.product"
#: Columns that no two products share.
_UNIQUE = ("slug", "external_reference")
#: The rule between them is ``Product.clean``'s.
_IDENTIFIERS = ("gtin", "mpn", "no_identifiers")

SINCE = _("Someone changed this after the import, so it stays as it is.")
GONE = _("What was here before the import is no longer in your store.")
TAKEN = _("Another product has the value from before now.")
OTHER_TEXTS = _(
    "The name stays, as the product has other texts in this language."
)
SET_SINCE = _("The stock was set again after the import, so it stays.")
DELETED = _("The product was deleted after the import.")
ON_A_PAGE = _(
    "Pages of your store show it, so it stays as it is: %(pages)s. Take it "
    "off them first, then hide or delete it."
)


#: The history's reason for a stock that ``StockManager.set_stock`` saved: the
#: stock log says whose it was.
_STOCK_SAVED = "StockManager: set_stock"


def reason_of(job_id: int) -> str:
    """What the history and the stock log say of the undo of an import."""
    return f"undo of {import_reason(job_id)}"


def import_reason(job_id: int) -> str:
    return f"catalogue import #{job_id}"


# -- a product the import changed --------------------------------------------


@dataclass
class Back:
    """What a row of an undo does to its product."""

    #: What to give the product, by column.
    values: dict[str, Any] = field(default_factory=dict)
    #: Why a column stays as it is.
    stays: dict[str, StrOrPromise] = field(default_factory=dict)
    #: What happens to its pictures.
    pictures: PicturesBack | None = None
    #: What there is to know of a column that does go back.
    told: dict[str, StrOrPromise] = field(default_factory=dict)

    def keep(self, keys: Iterable[str], why: StrOrPromise) -> None:
        for key in keys:
            self.values.pop(key, None)
            self.stays[key] = why


def values_from_before(
    product: Product,
    source: CatalogueImportRow,
    known: Known,
    *,
    job_id: int,
    shown: Mapping[int, str],
    only: Collection[str] | None = None,
) -> Back:
    """What *source*, a row of the import *job_id*, changed on *product* and
    can go back now. *shown* has the products that pages show, which
    are not turned off. *only* limits it to the columns a person was shown."""
    back = Back()
    specs = {**FIELDS, **known.relations}
    keys = [
        key
        for key in source.wrote
        if key not in PICTURES and (only is None or key in only)
    ]
    if not PICTURES.isdisjoint(source.wrote) and (
        only is None or IMAGES in only
    ):
        back.pictures = pictures_from_before(product, source)
    inverted: dict[str, tuple[Stored, Stored]] = {}
    for key in keys:
        if key == STOCK:
            continue
        kept, after = source.changes[key]
        after = source.wrote_by_number.get(key, after)
        before = (source.by_number or {}).get(key, kept)
        if _is_there(specs[key], before):
            inverted[key] = (after, before)
        else:
            back.stays[key] = GONE
    if not inverted.keys().isdisjoint(PRICE_COLUMNS) and "vat" in back.stays:
        # One decision, as when they were changed.
        for key in PRICE_COLUMNS:
            if inverted.pop(key, None):
                back.stays[key] = GONE
    beside = {
        key: source.beside.get(key, source.changes.get(key, (None, None))[1])
        for key in beside_keys(inverted)
    }
    back.values, left = to_make(product, inverted, beside, specs)
    back.keep(left, SINCE)
    if back.values.get(ACTIVE) is False and product.pk in shown:
        back.keep([ACTIVE], ON_A_PAGE % {"pages": shown[product.pk]})
    _leave_taken(product, back)
    _leave_named(product, back)
    _leave_identifiers(product, back)
    if STOCK in keys:
        _stock_from_before(product, job_id, back)
    return back


def _is_there(spec: Field | Relation, before: Stored) -> bool:
    """Whether the store still has what *before* names."""
    try:
        value = spec.value(before)
    except CellError:
        return False
    return spec.key != "vat" or Vat.objects.filter(value=value).exists()


def _leave_taken(product: Product, back: Back) -> None:
    for key in _UNIQUE:
        value = back.values.get(key)
        if (
            value
            and Product.objects.filter(**{key: value})
            .exclude(pk=product.pk)
            .exists()
        ):
            back.keep([key], TAKEN)


def _leave_named(product: Product, back: Back) -> None:
    """A text needs the product's name in its language, and a product needs
    one name: such a name stays."""
    rows = {row.language_code: row for row in product.translations.all()}
    emptied = {
        language
        for language in rows
        if f"name_{language}" in back.values
        and not back.values[f"name_{language}"]
    }
    named = {code for code, row in rows.items() if row.name}
    for language in sorted(emptied):
        left = texts_of(rows[language]).keys() - {"name"}
        left -= {
            name
            for name in TEXTS
            if f"{name}_{language}" in back.values
            and not back.values[f"{name}_{language}"]
        }
        gets = {name for name in TEXTS if back.values.get(f"{name}_{language}")}
        if left or gets or named <= emptied:
            back.keep([f"name_{language}"], OTHER_TEXTS)
            named.add(language)
            emptied = emptied - {language}


def _leave_identifiers(product: Product, back: Back) -> None:
    """A product without identifiers has none: what someone gave it since
    stays, and so does what would contradict it."""

    def will_have(key: str) -> Any:
        return back.values.get(key, FIELDS[key].of(product))

    if will_have("no_identifiers") and (will_have("gtin") or will_have("mpn")):
        back.keep([key for key in _IDENTIFIERS if key in back.values], SINCE)


def _stock_from_before(product: Product, job_id: int, back: Back) -> None:
    """The stock less what the import added to it. Not when someone set it
    since: a count is the truth, whatever the import did before it."""
    logs = StockLog.objects.filter(product_id=product.pk).order_by("-pk")
    own = logs.filter(
        reason_code=StockLogReason.CATALOGUE_IMPORT,
        reason=import_reason(job_id),
    ).first()
    if own is None or _was_set_since(logs.filter(pk__gt=own.pk)):
        back.keep([STOCK], SET_SINCE)
        return
    stock = product.stock - own.quantity_delta
    if stock < 0:
        back.told[STOCK] = gettext(
            "%(count)d more were sold than there were before the import, so "
            "the stock becomes 0."
        ) % {"count": -stock}
        stock = 0
    if stock != product.stock:
        back.values[STOCK] = stock


def _was_set_since(logs: Any) -> bool:
    """Whether one of *logs* set the stock to a number, but for an import
    that was itself undone. An order only moves it, without a code."""
    coded = list(
        logs.exclude(reason_code="").values_list("reason_code", "reason")
    )
    undone = {
        reason
        for code, reason in coded
        if code == StockLogReason.CATALOGUE_UNDO
    }
    return any(
        code != StockLogReason.CATALOGUE_UNDO
        and f"undo of {reason}" not in undone
        for code, reason in coded
    )


# -- a product the import made ----------------------------------------------


def why_not_removed(
    ids: Collection[int], source: CatalogueImport
) -> dict[int, str]:
    """Those of the products *ids*, made by the import *source*, that are not
    to be removed, and why. A save by anyone else leaves a history row, and a
    stock that moved a log row."""
    own = import_reason(source.job_id)
    edited = [
        *get_history_model_for_model(Product)
        .objects.filter(id__in=ids)
        .exclude(history_change_reason__in=(own, _STOCK_SAVED))
        .values_list("id", flat=True),
        *StockLog.objects.filter(product_id__in=ids)
        .exclude(reason=own)
        .values_list("product_id", flat=True),
    ]
    return dict.fromkeys(
        edited, gettext("Someone changed it after the import.")
    ) | {
        pk: in_use(what)
        for pk, what in used(
            Product,
            ids,
            but={_OF_A_PICTURE: Q(pk__in=untouched_of(source, ids))},
        ).items()
    }


# -- the rows ----------------------------------------------------------------


def plan(this: CatalogueImport) -> Iterator[int]:
    """Write what the undo *this* would do, and how many rows it has so far,
    after each chunk."""
    source = source_of(this)
    known = Known(new_groups=making.new_groups(source))
    pages = DocumentUses()
    total = 0
    rows = (
        source.rows.all()
        .undoable()
        .exclude(number__in=_undone(source).values("number"))
        .order_by("number")
    )
    for chunk in batched(rows.iterator(chunk_size=CHUNK), CHUNK):
        CatalogueImportRow.objects.bulk_create(
            _planned(this, source, chunk, known, pages)
        )
        total += len(chunk)
        yield total
    plan_names(this, source, pages)


def _undone(source: CatalogueImport) -> CatalogueImportRowQuerySet:
    """The rows of *source* that an undo has dealt with, as its own rows."""
    return CatalogueImportRow.objects.filter(
        catalogue_import__undoes=source,
        state__in=(CatalogueRowState.APPLIED, CatalogueRowState.PARTLY),
    )


def _planned(
    this: CatalogueImport,
    source: CatalogueImport,
    chunk: Sequence[CatalogueImportRow],
    known: Known,
    pages: DocumentUses,
) -> list[CatalogueImportRow]:
    products = (
        Product.objects.select_related("vat")
        .prefetch_related(
            "translations",
            "tags",
            "product_attributes",
            "highlights__translations",
        )
        .in_bulk([row.product_id for row in chunk])
    )
    known.shared.follow(list(products.values()))
    made = [
        product.pk
        for row in chunk
        if row.action == CatalogueRowAction.CREATE
        and (product := products.get(row.product_id))
    ]
    why = why_not_removed(made, source)
    turned_on = [
        row.product_id
        for row in chunk
        if ACTIVE in row.wrote and row.product_id is not None
    ]
    shown = pages.of(ReferenceKind.PRODUCT, [*made, *turned_on])
    planned = []
    for old in chunk:
        row = CatalogueImportRow(
            catalogue_import=this,
            number=old.number,
            code=old.code,
            product_id=old.product_id,
            action=CatalogueRowAction.UNCHANGED,
        )
        planned.append(row)
        product = products.get(old.product_id)
        if product is None or product.is_deleted:
            _tell(row, "", DELETED)
        elif old.action == CatalogueRowAction.CREATE:
            if product.pk in shown:
                _tell(row, "", ON_A_PAGE % {"pages": shown[product.pk]})
            elif stays := why.get(product.pk):
                _tell(row, "", stays)
                _plan_hiding(row, product)
            else:
                row.action = CatalogueRowAction.DELETE
        else:
            back = values_from_before(
                product, old, known, job_id=source.job_id, shown=shown
            )
            _plan_values(row, product, back, known)
    return planned


def _tell(row: CatalogueImportRow, column: str, text: StrOrPromise) -> None:
    row.problems.append(Problem(column, str(text), blocks=False).as_json())


def _plan_hiding(row: CatalogueImportRow, product: Product) -> None:
    if product.active:
        row.action = CatalogueRowAction.UPDATE
        row.changes = {ACTIVE: (1, 0)}


def _plan_values(
    row: CatalogueImportRow, product: Product, back: Back, known: Known
) -> None:
    specs = {**FIELDS, **known.relations}
    for key, value in back.values.items():
        spec = specs[key]
        row.changes[key] = (
            spec.stored(now_of(spec, product, value)),
            spec.stored(value),
        )
    if back.pictures:
        row.changes[IMAGES] = back.pictures.change()
    for key, text in (back.stays | back.told).items():
        _tell(row, key, text)
    if not row.changes:
        return
    row.action = CatalogueRowAction.UPDATE
    if not row.changes.keys().isdisjoint(("price", "vat")):
        rate = back.values.get("vat", product.vat.value)
        price = back.values.get("price", product.price.amount)
        row.with_vat = [
            cells.stored(cells.MONEY.write(price_with_vat(*each)))
            for each in (
                (product.price.amount, product.vat.value),
                (price, rate),
            )
        ]


def pages_of(this: CatalogueImport) -> DocumentUses:
    """What the pages of the store show, for the rows and the names of the
    undo *this*. Read here if something could go, before a row is locked.
    Raises ``DraftsUnread``."""
    pages = DocumentUses()
    if (
        this.rows.filter(
            Q(action=CatalogueRowAction.DELETE) | Q(changes__has_key=ACTIVE)
        ).exists()
        or this.names.filter(kind=CatalogueNameKind.CATEGORY).exists()
    ):
        pages.prepare()
    return pages


def take_back(
    this: CatalogueImport,
    row: CatalogueImportRow,
    known: Known,
    pages: DocumentUses,
) -> CatalogueRowState:
    """Do what *row* of the undo *this* says, in the caller's transaction, as
    far as it still can be done, without a word to shoppers: they are told of
    what the merchant decides, not of a mistake put right. Returns what became
    of it. Raises as ``save_changes`` does."""
    source = source_of(this)
    if _undone(source).filter(number=row.number).exists():
        # A second undo of the same import was applied first.
        return CatalogueRowState.APPLIED
    old = source.rows.get(number=row.number)
    product = locked(row.product_id)
    with untold():
        if old.action == CatalogueRowAction.CREATE:
            return _take_away(this, row, product, source, pages)
        if not row.changes.keys().isdisjoint((TAGS, ATTRIBUTES)):
            known.shared.follow([product])
        back = values_from_before(
            product,
            old,
            known,
            job_id=source.job_id,
            shown=_shown(product, pages) if ACTIVE in row.changes else {},
            only=row.changes,
        )
        row.wrote = list(back.values)
        row.left = sorted(back.stays)
        for key, text in back.stays.items():
            _tell(row, key, text)
        _save(this, product, back.values, known)
        if back.pictures:
            put_pictures_back(product, back.pictures)
            row.wrote.append(IMAGES)
    return CatalogueRowState.PARTLY if row.left else CatalogueRowState.APPLIED


def _shown(product: Product, pages: DocumentUses) -> dict[int, str]:
    """What shows *product*, held so until the transaction ends."""
    hold_documents()
    return pages.of(ReferenceKind.PRODUCT, [product.pk])


def _save(
    this: CatalogueImport,
    product: Product,
    values: Mapping[str, Any],
    known: Known,
) -> None:
    save_values(
        product,
        values,
        {**FIELDS, **known.relations},
        staff_id=this.applied_by_id,
        reason=reason_of(source_of(this).job_id),
        stock_reason=StockLogReason.CATALOGUE_UNDO,
    )


def _take_away(
    this: CatalogueImport,
    row: CatalogueImportRow,
    product: Product,
    source: CatalogueImport,
    pages: DocumentUses,
) -> CatalogueRowState:
    """Remove a product the import made, or hide it when that is what the row
    says or when it came into use since. One that a page shows stays as it is:
    hidden or gone, it would leave the page with an empty block that cannot be
    published again."""
    shown = _shown(product, pages)
    if shown:
        _tell(row, "", ON_A_PAGE % {"pages": shown[product.pk]})
        return CatalogueRowState.PARTLY
    removes = row.action == CatalogueRowAction.DELETE
    why = why_not_removed([product.pk], source).get(product.pk)
    if removes and not why:
        product.changed_by_id = this.applied_by_id
        product._change_reason = reason_of(source.job_id)
        # Not the soft delete, which keeps its code from the next import.
        models.Model.delete(product)
        return CatalogueRowState.APPLIED
    if product.active:
        _save(this, product, {ACTIVE: False}, Known())
        row.wrote = [ACTIVE]
    if not removes:
        return CatalogueRowState.APPLIED
    _tell(row, "", gettext("%(why)s It was hidden instead.") % {"why": why})
    return CatalogueRowState.PARTLY
