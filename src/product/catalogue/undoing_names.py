"""The names an undo removes: the brands, tags, categories, attributes, values
and groups that the import made, and the titles it gave a group.

One goes when nothing in the store uses it once the rows are undone, and
nobody changed it since; else it stays and says why."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from itertools import batched
from typing import Any, NamedTuple

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext

from builder.models import ReferenceKind
from builder.uses import DocumentUses, hold_documents
from core.models import lock_ordering_before
from core.utils.translations import translation_rows
from product.catalogue import cells, making
from product.catalogue.relations import (
    ATTRIBUTES,
    BRAND,
    CATEGORY,
    GROUP,
    TAGS,
)
from product.catalogue.uses import in_use, used
from product.enum.catalogue import (
    CatalogueNameKind,
    CatalogueNameState,
    CatalogueRowAction,
)
from product.models.attribute import Attribute
from product.models.attribute_value import AttributeValue
from product.models.brand import Brand
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportName,
)
from product.models.category import ProductCategory
from product.models.product import Product
from product.models.variant_group import ProductVariantGroup
from tag.models.tag import Tag

#: Names looked at together.
CHUNK = 500


def source_of(this: CatalogueImport) -> CatalogueImport:
    source = this.undoes
    assert source is not None
    return source


def texts_of(row: models.Model) -> dict[str, Any]:
    """The texts of a translation that are not empty."""
    return {
        each.name: value
        for each in row._meta.concrete_fields
        if each.name not in ("id", "master", "language_code")
        and (value := getattr(row, each.name))
    }


class _Kind(NamedTuple):
    model: type[models.Model]
    #: The field of its texts, or of its own when it has none.
    text: str
    #: What points at it when a product has it, and what says which product.
    link: str = ""
    of: str = ""
    #: The column of a file that names it.
    column: str = ""


_KINDS: dict[str, _Kind] = {
    CatalogueNameKind.BRAND: _Kind(
        Brand, "name", "product.product.brand", "pk", BRAND
    ),
    CatalogueNameKind.TAG: _Kind(
        Tag, "label", "tag.taggeditem.tag", "object_id", TAGS
    ),
    CatalogueNameKind.CATEGORY: _Kind(
        ProductCategory, "name", "product.product.category", "pk", CATEGORY
    ),
    CatalogueNameKind.ATTRIBUTE: _Kind(Attribute, "name"),
    CatalogueNameKind.VALUE: _Kind(
        AttributeValue,
        "value",
        "product.productattribute.attribute_value",
        "product_id",
        ATTRIBUTES,
    ),
    CatalogueNameKind.GROUP: _Kind(
        ProductVariantGroup,
        "name",
        "product.product.variant_group",
        "pk",
        GROUP,
    ),
}


def plan_names(
    this: CatalogueImport, source: CatalogueImport, pages: DocumentUses
) -> None:
    """Write the names that would go, the last one made first, and those that
    would stay."""
    # A title given back once is not given back again: what it is now, someone
    # decided since.
    done = CatalogueImportName.objects.filter(
        catalogue_import__undoes=source, state=CatalogueNameState.CHANGED
    )
    entries = list(
        source.names.all()
        .made()
        .exclude(
            state=CatalogueNameState.CHANGED,
            made_id__in=done.values("made_id"),
        )
        .order_by("-pk")
    )
    going: dict[str, set[int]] = defaultdict(set)
    planned: list[CatalogueImportName] = []
    for kind in reversed(CatalogueNameKind):
        made = [
            entry
            for entry in entries
            if entry.kind == kind and entry.state == CatalogueNameState.CREATED
        ]
        for some in batched(made, CHUNK):
            planned += _planned_names(this, some, going, pages)
    planned += [
        name
        for entry in entries
        if entry.state == CatalogueNameState.CHANGED
        and (name := _planned_titles(this, entry)) is not None
    ]
    CatalogueImportName.objects.bulk_create(planned, batch_size=1000)


def _planned_names(
    this: CatalogueImport,
    entries: Sequence[CatalogueImportName],
    going: dict[str, set[int]],
    pages: DocumentUses,
) -> list[CatalogueImportName]:
    """The *entries*, of one kind, as names of the undo. *going* has the ids
    of those that go, by kind, and gets these."""
    kind = _KINDS[entries[0].kind]
    ids = [entry.made_id for entry in entries if entry.made_id is not None]
    rows: Any = kind.model._base_manager
    if kind.model is not Brand:
        rows = rows.prefetch_related("translations")
    rows = rows.in_bulk(ids)
    released: Any = this.rows.filter(product_id__isnull=False).filter(
        Q(action=CatalogueRowAction.DELETE) | Q(changes__has_key=kind.column)
    )
    but: dict[str, Q | None] = {
        # Those are looked at one by one below.
        "product.productcategory.parent": None,
        "product.attributevalue.attribute": Q(
            pk__in=going[CatalogueNameKind.VALUE]
        ),
    }
    if kind.link:
        its = Q(**{f"{kind.of}__in": released.values("product_id")})
        if kind.model is Tag:
            its &= Q(content_type=ContentType.objects.get_for_model(Product))
        but[kind.link] = its
    users = used(kind.model, ids, but=but)
    if kind.model is ProductCategory:
        users |= pages.of(ReferenceKind.CATEGORY, ids)
    children: dict[int, list[int]] = defaultdict(list)
    if kind.model is ProductCategory:
        for pk, parent_id in ProductCategory.objects.filter(
            parent_id__in=ids
        ).values_list("pk", "parent_id"):
            children[parent_id].append(pk)
    planned = []
    for entry in entries:
        pk = entry.made_id
        row = rows.get(pk)
        if pk is None or row is None:
            continue
        stays = _why_it_stays(row, entry, users.get(pk))
        if not stays and not going[entry.kind].issuperset(children[pk]):
            stays = in_use(str(ProductCategory._meta.verbose_name_plural))
        if not stays:
            going[entry.kind].add(pk)
        planned.append(
            CatalogueImportName(
                catalogue_import=this,
                kind=entry.kind,
                name=entry.name,
                rows=entry.rows,
                is_variant=entry.is_variant,
                made_id=pk,
                stays=stays,
                state=CatalogueNameState.LEFT
                if stays
                else CatalogueNameState.WAITING,
            )
        )
    return planned


def _why_it_stays(
    row: Any, entry: CatalogueImportName, user: str | None
) -> str:
    """Why *row*, which the import made for *entry*, is not to be removed, or
    ``""``."""
    if user:
        return in_use(user)
    if not _is_as_made(row, entry):
        return gettext("Someone changed it after the import.")
    return ""


def _is_as_made(row: Any, entry: CatalogueImportName) -> bool:
    """Whether nobody edited *row* since the import made it."""
    if entry.made_as != making.made_as(row):
        return False
    if isinstance(row, Brand):
        # Its name is no translation.
        return True
    texts = [
        (text.language_code, texts_of(text))
        for text in translation_rows(row).all()
    ]
    if entry.kind == CatalogueNameKind.GROUP:
        return {code: each.get("name", "") for code, each in texts if each} == {
            code: new for code, (_before, new) in entry.titles.items() if new
        }
    return [each for _code, each in texts] == [
        {_KINDS[entry.kind].text: _label(entry)}
    ]


def _label(entry: CatalogueImportName) -> str:
    """What the import called the row it made."""
    if entry.kind == CatalogueNameKind.CATEGORY:
        return cells.PATH.read(entry.name)[-1]
    if entry.kind == CatalogueNameKind.VALUE:
        [(_attribute, [label])] = cells.ATTRIBUTES.read(entry.name)
        return label
    return str(cells.NAME_OR_NUMBER.read(entry.name))


def _titles_now(group: ProductVariantGroup) -> dict[str, str]:
    return {
        text.language_code: cells.tidy(text.name or "")
        for text in translation_rows(group).all()
    }


def _planned_titles(
    this: CatalogueImport, entry: CatalogueImportName
) -> CatalogueImportName | None:
    """The titles that the import gave a group of the store and it still has,
    to go back."""
    group = ProductVariantGroup.objects.filter(pk=entry.made_id).first()
    if group is None:
        return None
    now = _titles_now(group)
    titles = {
        code: (new, before)
        for code, (before, new) in entry.titles.items()
        if now.get(code, "") == new and new != (before or "")
    }
    if not titles:
        return None
    return CatalogueImportName(
        catalogue_import=this,
        kind=entry.kind,
        name=entry.name,
        rows=entry.rows,
        titles=titles,
        made_id=entry.made_id,
    )


def take_names(this: CatalogueImport, pages: DocumentUses) -> bool:
    """Remove the next names of the undo *this*, and give groups their titles
    from before. Returns whether there were any."""
    return making.deal_with_names(
        this, lambda entry: _take_name(this, entry, pages)
    )


def _take_name(
    this: CatalogueImport, entry: CatalogueImportName, pages: DocumentUses
) -> None:
    """Remove what *entry* names, or give the group its title from before,
    unless someone uses or changed it meanwhile, and say so on *entry*. The
    row is locked, so who gives it to a product now waits, and then finds it
    gone or keeps it."""
    this_one = _KINDS[entry.kind].model._base_manager.filter(pk=entry.made_id)
    lock_ordering_before(this_one)
    row: Any = this_one.select_for_update().first()
    if row is None:
        entry.state = CatalogueNameState.REMOVED
        return
    if entry.titles:
        entry.state = _give_back_titles(row, entry)
        if entry.state == CatalogueNameState.LEFT:
            entry.stays = gettext("Someone changed it after the import.")
        return
    made = (
        source_of(this)
        .names.select_related("catalogue_import")
        .get(
            kind=entry.kind,
            made_id=entry.made_id,
            state=CatalogueNameState.CREATED,
        )
    )
    users = used(type(row), [row.pk])
    if entry.kind == CatalogueNameKind.CATEGORY:
        hold_documents()
        users |= pages.of(ReferenceKind.CATEGORY, [row.pk])
    entry.stays = _why_it_stays(row, made, users.get(row.pk))
    if entry.stays:
        entry.state = CatalogueNameState.LEFT
        return
    row.delete()
    entry.state = CatalogueNameState.REMOVED


def _give_back_titles(
    group: ProductVariantGroup, entry: CatalogueImportName
) -> CatalogueNameState:
    now = _titles_now(group)
    ours = {
        code: before or ""
        for code, (new, before) in entry.titles.items()
        if now.get(code, "") == new
    }
    for code, before in ours.items():
        if not before:
            group.delete_translation(code)
            continue
        group.set_current_language(code)
        group.name = before
    group.save()
    return CatalogueNameState.CHANGED if ours else CatalogueNameState.LEFT
