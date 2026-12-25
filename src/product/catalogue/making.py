"""Making the names an import needs, before its first row.

Each is made in a transaction of its own that also says so on its
``CatalogueImportName``, which it holds locked, and only when the store still
does not have it: an import that was cut goes on at the next name, two copies
of a task never make one twice, and one that staff made meanwhile is used.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from django.db import IntegrityError, OperationalError, models, transaction

from core.utils.i18n import store_language
from product.catalogue import cells, locks
from product.catalogue.cells import CellError, Ref
from product.catalogue.relations import Known
from product.enum.catalogue import CatalogueNameKind, CatalogueNameState
from product.models.attribute import Attribute
from product.models.attribute_value import AttributeValue
from product.models.brand import Brand
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportName,
)
from product.models.category import ProductCategory
from product.models.variant_group import ProductVariantGroup
from tag.models.tag import Tag

logger = logging.getLogger(__name__)

#: Names made in one task.
MAKE_CHUNK = 200


MODELS: dict[str, type[models.Model]] = {
    CatalogueNameKind.BRAND: Brand,
    CatalogueNameKind.TAG: Tag,
    CatalogueNameKind.CATEGORY: ProductCategory,
    CatalogueNameKind.ATTRIBUTE: Attribute,
    CatalogueNameKind.VALUE: AttributeValue,
    CatalogueNameKind.GROUP: ProductVariantGroup,
}


def made_as(row: models.Model) -> dict[str, Any]:
    """What staff can change of *row* beside its texts. Not its place among
    others, which moves when one of them goes."""
    return {
        each.attname: getattr(row, each.attname)
        for each in row._meta.concrete_fields
        if each.editable and not each.primary_key and each.name != "sort_order"
    }


class _Missing(Exception):
    """The store does not have the name: (what it would be called, the id of
    the category or the attribute it goes under)."""

    def __init__(self, label: str, under: int | None = None) -> None:
        super().__init__(label)
        self.label = label
        self.under = under


def make_names(this: CatalogueImport) -> bool:
    """Make the next names of an import. Returns whether there were any."""
    known = Known()

    def make(entry: CatalogueImportName) -> None:
        entry.state, entry.made_id = _made(this, entry, known)
        if entry.state == CatalogueNameState.CREATED:
            row = MODELS[entry.kind]._base_manager.get(pk=entry.made_id)
            entry.made_as = made_as(row)

    return deal_with_names(this, make)


def deal_with_names(
    this: CatalogueImport, deal: Callable[[CatalogueImportName], None]
) -> bool:
    """Let *deal* do what the next names of an import, or of an undo, are for
    and set on each what became of it, for as long as the import goes on.
    Returns whether there were any. One that fails is left as it is, and the
    rows that need it say so."""
    waiting = list(this.names.all().waiting().values_list("pk", flat=True))
    for pk in waiting[:MAKE_CHUNK]:
        try:
            with transaction.atomic():
                if not locks.goes_on(this):
                    break
                entry = (
                    CatalogueImportName.objects.all()
                    .waiting()
                    .select_for_update()
                    .filter(pk=pk)
                    .first()
                )
                if entry is None:
                    # Another copy of the task was here.
                    continue
                locks.limit_waits()
                deal(entry)
                entry.save(
                    update_fields=["state", "made_id", "made_as", "stays"]
                )
        except OperationalError as error:
            if not locks.waited_too_long(error):
                raise
            _leave(pk)
        except locks.NOT_ABOUT_ONE:
            raise
        except Exception:
            logger.exception(
                "Name %s of catalogue job %s could not be dealt with",
                pk,
                this.job_id,
            )
            _leave(pk)
    return bool(waiting)


def _leave(pk: int) -> None:
    CatalogueImportName.objects.all().waiting().filter(pk=pk).update(
        state=CatalogueNameState.LEFT
    )


def new_groups(this: CatalogueImport) -> dict[str, int]:
    """The groups made for an import, by the name that ties their rows."""
    return {
        str(name): made_id
        for cell, made_id in this.names.filter(
            kind=CatalogueNameKind.GROUP, state=CatalogueNameState.CREATED
        ).values_list("name", "made_id")
        if isinstance(name := cells.NAME_OR_NUMBER.read(cell), str)
    }


def _made(
    this: CatalogueImport, entry: CatalogueImportName, known: Known
) -> tuple[CatalogueNameState, int | None]:
    """Make *entry* and return what became of it, and its id."""
    if entry.kind == CatalogueNameKind.GROUP:
        return _group(entry)
    try:
        return CatalogueNameState.THERE, _found(this, entry, known)
    except CellError:
        # Someone gave its name to several, or what it goes under is gone.
        # The rows that need it say so.
        return CatalogueNameState.LEFT, None
    except _Missing as missing:
        # Staff may have made it since *known* was read, up to 200 names ago.
        there = _made_since(entry, missing)
        if len(there) > 1:
            return CatalogueNameState.LEFT, None
        if there:
            return CatalogueNameState.THERE, there[0]
        try:
            with transaction.atomic():
                made = _create(this, entry, missing)
        except IntegrityError:
            # A brand of this name, made a moment ago.
            return CatalogueNameState.THERE, None
        return CatalogueNameState.CREATED, made


def _made_before(
    this: CatalogueImport, kind: CatalogueNameKind, name: Any
) -> int | None:
    """The id of a name this import made or found."""
    return (
        this.names.filter(kind=kind, name=name, made_id__isnull=False)
        .values_list("made_id", flat=True)
        .first()
    )


def _found(
    this: CatalogueImport, entry: CatalogueImportName, known: Known
) -> int:
    """The id of the row that has the name. Raises ``_Missing``, and
    ``CellError`` when it can neither be found nor made."""
    shared = known.shared
    if entry.kind == CatalogueNameKind.CATEGORY:
        *above, label = cells.PATH.read(entry.name)
        if (pk := shared.categories.pick(entry.name)) is not None:
            return pk
        if not above:
            raise _Missing(label)
        parent = str(cells.PATH.write(above))
        raise _Missing(
            label,
            _needed(
                _made_before(this, CatalogueNameKind.CATEGORY, parent)
                or shared.categories.pick(parent)
            ),
        )
    if entry.kind == CatalogueNameKind.VALUE:
        [(attribute, [label])] = cells.ATTRIBUTES.read(entry.name)
        attribute_id = _needed(
            _made_before(
                this,
                CatalogueNameKind.ATTRIBUTE,
                cells.NAME_OR_NUMBER.write(attribute),
            )
            or shared.attributes.pick(attribute)
        )
        values = shared.values.get(attribute_id)
        pk = values.pick(label) if values else None
        if pk is None:
            raise _Missing(label, attribute_id)
        return pk
    names = {
        CatalogueNameKind.BRAND: shared.brands,
        CatalogueNameKind.TAG: shared.tags,
        CatalogueNameKind.ATTRIBUTE: shared.attributes,
    }[CatalogueNameKind(entry.kind)]
    label = cells.NAME_OR_NUMBER.read(entry.name)
    pk = names.pick(label)
    if pk is None:
        raise _Missing(str(label))
    return pk


def _needed(pk: int | None) -> int:
    if pk is None:
        raise CellError("")
    return pk


def _made_since(entry: CatalogueImportName, missing: _Missing) -> list[int]:
    """The ids of the rows that have the name now, in whatever language."""
    name, under = missing.label, missing.under
    found: Any
    if entry.kind == CatalogueNameKind.BRAND:
        found = Brand.objects.filter(name__iexact=name)
    elif entry.kind == CatalogueNameKind.TAG:
        found = Tag.objects.filter(translations__label=name)
    elif entry.kind == CatalogueNameKind.ATTRIBUTE:
        found = Attribute.objects.filter(translations__name=name)
    elif entry.kind == CatalogueNameKind.VALUE:
        found = AttributeValue.objects.filter(
            attribute_id=under, translations__value=name
        )
    else:
        found = ProductCategory.objects.filter(
            parent_id=under, translations__name=name
        )
    return sorted(set(found.values_list("pk", flat=True)))


def _create(
    this: CatalogueImport, entry: CatalogueImportName, missing: _Missing
) -> int:
    name = missing.label
    if entry.kind == CatalogueNameKind.BRAND:
        return Brand.objects.create(name=name).pk
    if entry.kind == CatalogueNameKind.TAG:
        return _saved(Tag(), label=name)
    if entry.kind == CatalogueNameKind.ATTRIBUTE:
        return _saved(Attribute(is_variant=entry.is_variant), name=name)
    if entry.kind == CatalogueNameKind.VALUE:
        return _saved(AttributeValue(attribute_id=missing.under), value=name)
    # As its products: in the store only when the upload says so.
    return _saved(
        ProductCategory(parent_id=missing.under, active=this.publish_new),
        name=name,
    )


def _saved(row: Any, **texts: str) -> int:
    row.set_current_language(store_language())
    for name, text in texts.items():
        setattr(row, name, text)
    row.save()
    return row.pk


def _group(
    entry: CatalogueImportName,
) -> tuple[CatalogueNameState, int | None]:
    """Make a group, or give one of the store its new title."""
    name = cells.NAME_OR_NUMBER.read(entry.name)
    if not isinstance(name, Ref):
        group = ProductVariantGroup()
        _give_titles(
            group, {code: new for code, (_, new) in entry.titles.items()}
        )
        return CatalogueNameState.CREATED, group.pk
    group = (
        ProductVariantGroup.objects.select_for_update()
        .filter(pk=name.id)
        .first()
    )
    if group is None:
        return CatalogueNameState.LEFT, None
    now = {
        text.language_code: cells.tidy(text.name or "")
        for text in group.translations.all()
    }
    wanted = {
        code: new
        for code, (before, new) in entry.titles.items()
        if now.get(code, "") != new
    }
    if not wanted:
        return CatalogueNameState.THERE, group.pk
    if any(
        now.get(code, "") != (entry.titles[code][0] or "") for code in wanted
    ):
        return CatalogueNameState.LEFT, group.pk
    _give_titles(group, wanted)
    return CatalogueNameState.CHANGED, group.pk


def _give_titles(group: ProductVariantGroup, titles: Mapping[str, str]) -> None:
    for code, title in titles.items():
        group.set_current_language(code)
        group.name = title
    group.save()
