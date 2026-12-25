"""Checking the columns that name other rows of the store: what each would
change, and the names it has not got yet."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from parler.models import TranslatableModel

from admin.search import fold
from core.utils.translations import parler_options
from product.catalogue import cells, groups
from product.catalogue.cells import CellError, Name, Ref
from product.catalogue.checked import CLEAR, Checked
from product.catalogue.columns import COLUMNS
from product.catalogue.reading import FileRefused
from product.catalogue.relations import (
    ATTRIBUTES,
    BRAND,
    CATEGORY,
    GROUP,
    HIGHLIGHTS,
    TAGS,
    Known,
    Relation,
)
from product.enum.catalogue import CatalogueNameKind
from product.models.attribute import Attribute
from product.models.attribute_value import AttributeValue
from product.models.brand import Brand
from product.models.category import ProductCategory
from product.models.highlight import ProductHighlight
from product.models.product import Product
from product.models.variant_group import ProductVariantGroup
from tag.models.tag import Tag

#: Column to language.
TITLES = {
    column.key: column.language
    for column in COLUMNS
    if column.key == f"{groups.TITLES}_{column.language}"
}
#: Those that name other rows, one by one; the group is the whole file's.
RELATED = (CATEGORY, BRAND, TAGS, ATTRIBUTES)
#: Every column that is checked here.
COLUMNS_OF_OTHERS = frozenset({*RELATED, *HIGHLIGHTS, *TITLES, GROUP})


def _field_of(model: type[models.Model], name: str) -> models.Field:
    field = model._meta.get_field(name)
    assert isinstance(field, models.Field)
    return field


def _translated_field(
    model: type[TranslatableModel], name: str
) -> models.Field:
    return _field_of(parler_options(model).root_model, name)


#: What the name of a new row of each kind is held to.
_NAMED = {
    CatalogueNameKind.BRAND: _field_of(Brand, "name"),
    CatalogueNameKind.TAG: _translated_field(Tag, "label"),
    CatalogueNameKind.CATEGORY: _translated_field(ProductCategory, "name"),
    CatalogueNameKind.ATTRIBUTE: _translated_field(Attribute, "name"),
    CatalogueNameKind.VALUE: _translated_field(AttributeValue, "value"),
}
_TITLE = _translated_field(ProductVariantGroup, "name")
_HIGHLIGHT = _translated_field(ProductHighlight, "text")

#: What may be created, by the choice at the upload that allows it.
NAMES_OF_PRODUCTS = frozenset(
    {
        CatalogueNameKind.BRAND,
        CatalogueNameKind.TAG,
        CatalogueNameKind.VALUE,
    }
)
STRUCTURE = frozenset({CatalogueNameKind.CATEGORY, CatalogueNameKind.ATTRIBUTE})


@dataclass
class NewName:
    """A name of the file that the store does not have."""

    near: str
    rows: list[int] = field(default_factory=list)


class Related:
    """Checks those columns of one file and keeps what its rows together
    say."""

    def __init__(
        self,
        *,
        may_create: frozenset[CatalogueNameKind],
        from_another_store: bool,
    ) -> None:
        self._may_create = may_create
        self._from_another_store = from_another_store
        self._known = Known(self._missing)
        #: The names that the cell being read would create.
        self._wanted: list[tuple[CatalogueNameKind, str, str]] = []
        #: (kind, the name as a cell holds it) to who names it.
        self.new_names: dict[tuple[CatalogueNameKind, str], NewName] = {}
        self._members: list[groups.Member] = []
        #: A brand to the letter case the file first writes it in.
        self._spelling: dict[str, str] = {}

    @property
    def relations(self) -> dict[str, Relation]:
        return self._known.relations

    def category_after(self, row: Checked, product: Product) -> int | None:
        """The category whose promotions *product* has once *row* is
        applied."""
        if CATEGORY not in row.changes:
            return product.category_id
        _before, after = row.changes[CATEGORY]
        return self._known.nearest_category(cells.PATH.read(after))

    def _missing(
        self, kind: CatalogueNameKind, name: str, label: str, near: str
    ) -> None:
        """A cell names something the store does not have: note it, or refuse
        it when the upload does not allow such a thing to be made."""
        if kind not in self._may_create:
            if near:
                why = _(
                    'Your store has no "%(name)s", but it has "%(near)s". '
                    "Look at the accents and the capital letters."
                ) % {"name": name, "near": near}
            else:
                why = _(
                    'Your store has no "%(name)s". Create it, or upload the '
                    "file again and allow the import to create it."
                ) % {"name": name}
            raise CellError(why)
        try:
            _NAMED[kind].clean(label, None)
        except ValidationError as error:
            raise CellError(" ".join(error.messages)) from error
        self._wanted.append((kind, name, near))

    def _note(self, row: Checked) -> None:
        for kind, name, near in dict.fromkeys(self._wanted):
            found = self.new_names.setdefault((kind, name), NewName(near))
            if row.number not in found.rows[-1:]:
                found.rows.append(row.number)
        if len(self.new_names) > settings.CATALOGUE_IMPORT_MAX_NEW_NAMES:
            raise FileRefused(
                _(
                    "The file would create more than %(limit)d brands, tags, "
                    "categories, attributes and values. Look whether each "
                    "column has what its name says, or import it in parts."
                )
                % {"limit": settings.CATALOGUE_IMPORT_MAX_NEW_NAMES}
            )
        self._wanted.clear()

    def _own_names(self, key: str, read: Any) -> Any:
        """What was read, for this store: a number is only the store's that
        wrote it, and a new brand is one in whatever letter case."""
        if self._from_another_store and any(
            isinstance(each, Ref) for each in _flat(read)
        ):
            raise CellError(
                _(
                    "This number is of the store the file was exported from. "
                    "Write the name instead."
                )
            )
        if key == BRAND and isinstance(read, str):
            read = cells.tidy(read)
            if self._known.shared.brands.named(read):
                return read
            return self._spelling.setdefault(read.casefold(), read)
        return read

    def relate(
        self, row: Checked, product: Product | None, key: str, read: Any
    ) -> None:
        """Put the change of a column that names other rows on *row*. Raises
        ``FileRefused`` when the file names too many new ones."""
        relation = self._known.relations[key]
        try:
            value = relation.find(
                relation.kind.read(None)
                if read == CLEAR
                else self._own_names(key, read)
            )
        except CellError as error:
            self._wanted.clear()
            row.error(key, error.why)
            return
        self._note(row)
        if product is None:
            if value:
                row.changes[key] = (None, relation.stored(value))
        elif not relation.holds(product, value):
            now = relation.of(product, value)
            row.changes[key] = (relation.stored(now), relation.stored(value))
            row.by_number[key] = relation.numbered(now)

    def highlights(
        self, row: Checked, product: Product | None, values: dict[str, Any]
    ) -> None:
        """The highlights of every language are one list: a place that is
        empty in all of them is none."""
        relations = self._known.relations
        read = {key: values.pop(key) for key in HIGHLIGHTS if key in values}
        given = {
            key: relations[key].find([] if texts == CLEAR else texts)
            for key, texts in read.items()
        }
        now = {
            key: relations[key].of(product, None) if product else ()
            for key in (HIGHLIGHTS if given else ())
        }
        if all(now[key] == texts for key, texts in given.items()):
            return
        for key, texts in given.items():
            for text in filter(None, texts):
                if not row.holds_to(key, _HIGHLIGHT, text):
                    return
        lists = [
            list(texts)
            for texts in zip_longest(*(now | given).values(), fillvalue="")
            if any(texts)
        ]
        for place, key in enumerate(now):
            texts = relations[key].find([each[place] for each in lists])
            if texts != now[key]:
                row.changes[key] = (
                    relations[key].stored(now[key]) if product else None,
                    relations[key].stored(texts),
                )

    def group(
        self, row: Checked, product: Product | None, values: dict[str, Any]
    ) -> None:
        """Keep what the row says of a variant group for ``settle``."""
        read: Name | None = values.pop(GROUP, None)
        titles = {
            TITLES[key]: "" if title == CLEAR else cells.tidy(title)
            for key in TITLES
            if (title := values.pop(key, None)) is not None
        }
        for language, title in titles.items():
            row.holds_to(f"{groups.TITLES}_{language}", _TITLE, title)
        current = product.variant_group_id if product else None
        leaves = read == CLEAR
        given = None if leaves else read
        if isinstance(given, Ref) and self._from_another_store:
            # There it says which products belong together: here too.
            given = str(given)
        if isinstance(given, Ref):
            try:
                self._known.group(given)
            except CellError as error:
                row.error(GROUP, error.why)
                return
        elif given is not None:
            given = cells.tidy(given)
            if not row.holds_to(GROUP, _TITLE, given):
                return
        new_attributes = self._new_attributes(row)
        if not (given or leaves or titles or (current and new_attributes)):
            return
        self._members.append(
            groups.Member(
                number=row.number,
                current=current,
                given=given,
                leaves=leaves,
                titles=titles,
                new_attributes=new_attributes,
            )
        )

    def _new_attributes(self, row: Checked) -> dict[str, frozenset[str]]:
        cell = row.changes.get(ATTRIBUTES, (None, None))[1]
        return {
            name: frozenset(map(str, values))
            for attribute, values in cells.ATTRIBUTES.read(cell)
            if values
            and (
                CatalogueNameKind.ATTRIBUTE,
                name := str(cells.NAME_OR_NUMBER.write(attribute)),
            )
            in self.new_names
        }

    def settle(self) -> groups.Settled:
        """What the rows together say of the variant groups."""
        titles = self._known.group_titles if self._members else {}
        return groups.settle(self._members, titles)

    def close_names(self) -> dict[tuple[CatalogueNameKind, str], str]:
        """The new names that differ from one of the store, or from another
        new one of the file, only in accents or letter case; and that one."""
        first: dict[tuple[CatalogueNameKind, str], str] = {}
        near = {}
        for (kind, name), found in self.new_names.items():
            other = first.setdefault((kind, fold(name)), name)
            if found.near or other != name:
                near[kind, name] = found.near or other
        return near


def _flat(read: Any) -> Iterable[Any]:
    """Every name in what was read from a cell."""
    if isinstance(read, list | tuple):
        for each in read:
            yield from _flat(each)
    else:
        yield read
