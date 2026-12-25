"""The columns that name other rows of the store: the category, the brand, the
tags, the attributes, the variant group, and the highlights.

In memory a row is its id, and one the store does not have yet its name. In a
cell, and in what an import keeps, it goes by what ``Names.written`` calls it.
"""

from __future__ import annotations

from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from functools import cached_property
from typing import Any, NoReturn

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from product.catalogue import cells
from product.catalogue.cells import CellError, Name, Ref, Stored
from product.catalogue.names import NO_SUCH_NUMBER, Names
from product.catalogue.rows import Shared, translated
from product.enum.catalogue import CatalogueNameKind
from product.models.highlight import ProductHighlight
from product.models.product import Product
from product.models.product_attribute import ProductAttribute
from product.models.variant_group import ProductVariantGroup

#: The id of a row, or the name of one that is to be made.
type Found = int | str
#: What to do about a name the store does not have: (its kind, the name as a
#: cell holds it, what the new row would be called, a name close to it).
#: Raises ``CellError`` where it may not be made.
type OnMissing = Callable[[CatalogueNameKind, str, str, str], None]

CATEGORY, BRAND, TAGS = "category", "brand", "tags"
ATTRIBUTES, GROUP = "attributes", "variant_group"
#: Those that name other rows, the groups aside.
RELATED = (CATEGORY, BRAND, TAGS, ATTRIBUTES)
HIGHLIGHTS = tuple(f"highlights_{code}" for code, _name in settings.LANGUAGES)

NUMBER_ALONE = _(
    "Write the number of a category by itself, without a path: #12."
)
EMPTY_LEVEL = _("A level of this path has no name.")


def not_there(
    kind: CatalogueNameKind, name: str, label: str, near: str
) -> NoReturn:
    raise CellError(_('Your store no longer has "%(name)s".') % {"name": name})


class Known:
    """What the store has that a file can name, read when first asked for."""

    def __init__(
        self,
        on_missing: OnMissing = not_there,
        *,
        new_groups: Mapping[str, int] | None = None,
    ) -> None:
        self._on_missing = on_missing
        #: The groups an import made, by the name that ties them in its file.
        self._new_groups = new_groups or {}

    @cached_property
    def shared(self) -> Shared:
        return Shared.load()

    @cached_property
    def group_titles(self) -> dict[int, dict[str, str]]:
        """The title of every variant group in each language."""
        return {
            group.pk: {
                code: cells.tidy(translated(group, "name", code))
                for code, _name in settings.LANGUAGES
            }
            for group in ProductVariantGroup.objects.order_by(
                "pk"
            ).prefetch_related("translations")
        }

    @cached_property
    def relations(self) -> dict[str, Relation]:
        found = [
            Category(CATEGORY, self),
            Brand(BRAND, self),
            Tags(TAGS, self),
            Attributes(ATTRIBUTES, self),
            Group(GROUP, self),
            *(Highlights(key, self) for key in HIGHLIGHTS),
        ]
        return {relation.key: relation for relation in found}

    # -- what a name means ------------------------------------------------

    def _pick(self, kind: CatalogueNameKind, names: Names, name: Name) -> Found:
        found = names.pick(name)
        if found is not None:
            return found
        name = cells.tidy(str(name))
        written = cells.NAME_OR_NUMBER.write(name)
        self._on_missing(kind, str(written), name, names.near(name))
        return name

    def category(self, path: Sequence[Name]) -> Found | None:
        names = self.shared.categories
        if not path:
            return None
        if len(path) == 1 and isinstance(path[0], Ref):
            return names.pick(path[0])
        levels = [level for level in path if isinstance(level, str)]
        if len(levels) < len(path):
            raise CellError(NUMBER_ALONE)
        if not all(levels):
            raise CellError(EMPTY_LEVEL)
        whole = str(cells.PATH.write(levels))
        if (found := names.pick(whole)) is not None:
            return found
        for depth, label in enumerate(levels, start=1):
            upto = str(cells.PATH.write(levels[:depth]))
            if names.pick(upto) is None:
                self._on_missing(
                    CatalogueNameKind.CATEGORY,
                    upto,
                    cells.tidy(label),
                    names.near(upto) or self.shared.near_path(levels[:depth]),
                )
        return whole

    def nearest_category(self, path: Sequence[Name]) -> int | None:
        """The category *path* names, or while it is still to be made the
        lowest one above it that the store has: what covers that one covers
        those under it."""
        if len(path) == 1 and isinstance(path[0], Ref):
            return self.shared.categories.pick(path[0])
        for depth in range(len(path), 0, -1):
            upto = str(cells.PATH.write(path[:depth]))
            if (found := self.shared.categories.pick(upto)) is not None:
                return found
        return None

    def brand(self, name: Name) -> Found | None:
        if name == "":
            return None
        return self._pick(CatalogueNameKind.BRAND, self.shared.brands, name)

    def tags(self, labels: Iterable[Name]) -> tuple[Found, ...]:
        """Each tag once, the store's in its order and then the new ones."""
        tags = self.shared.tags
        found = dict.fromkeys(
            self._pick(CatalogueNameKind.TAG, tags, label)
            for label in labels
            if label != ""
        )
        return _in_order(found, tags)

    def attributes(
        self, groups: Iterable[tuple[Name, Sequence[Name]]]
    ) -> tuple[tuple[Found, tuple[Found, ...]], ...]:
        """Each attribute once with its values, however often it is named."""
        found: dict[Found, dict[Found, None]] = {}
        for name, values in groups:
            attribute = self._pick(
                CatalogueNameKind.ATTRIBUTE, self.shared.attributes, name
            )
            mine = found.setdefault(attribute, {})
            for value in values:
                mine[self._value(attribute, value)] = None
        return tuple(
            (attribute, _in_order(found[attribute], self._values(attribute)))
            for attribute in _in_order(found, self.shared.attributes)
        )

    def _values(self, attribute: Found) -> Names:
        nothing = Names()
        if isinstance(attribute, str):
            return nothing
        return self.shared.values.get(attribute, nothing)

    def _value(self, attribute: Found, value: Name) -> Found:
        names = self._values(attribute)
        found = names.pick(value)
        if found is not None:
            return found
        label = cells.tidy(str(value))
        self._on_missing(
            CatalogueNameKind.VALUE,
            str(
                cells.ATTRIBUTES.write(
                    self.attribute_names([(attribute, [label])])
                )
            ),
            label,
            names.near(label),
        )
        return label

    def group(self, name: Name) -> Found | None:
        if name == "":
            return None
        if isinstance(name, Ref):
            if name.id not in self.group_titles:
                raise CellError(NO_SUCH_NUMBER % {"number": name})
            return name.id
        name = cells.tidy(name)
        if name not in self._new_groups:
            self._on_missing(CatalogueNameKind.GROUP, name, name, "")
            return name
        return self._new_groups[name]

    # -- what a file calls it ---------------------------------------------

    def attribute_names(
        self, groups: Iterable[tuple[Found, Iterable[Found]]]
    ) -> list[tuple[Name, list[Name]]]:
        return [
            (
                _called(self.shared.attributes, attribute),
                [_called(self._values(attribute), value) for value in values],
            )
            for attribute, values in groups
        ]


def _called(names: Names, found: Found) -> Name:
    return found if isinstance(found, str) else names.written(found)


def _in_order(found: Iterable[Found], names: Names) -> tuple[Found, ...]:
    found = list(found)
    return (
        *names.in_order(each for each in found if isinstance(each, int)),
        *(each for each in found if isinstance(each, str)),
    )


class Relation:
    """A column whose value is other rows, used as ``changes.Field`` is."""

    kind: cells.CellKind
    #: What ``Product.save(update_fields=...)`` names for it.
    saves: tuple[str, ...] = ()

    def __init__(self, key: str, known: Known) -> None:
        self.key = key
        self.known = known

    def find(self, read: Any) -> Any:
        """The value that what was read from a cell means."""
        raise NotImplementedError

    def called(self, value: Any) -> Any:
        """*value* as its cell is written."""
        raise NotImplementedError

    def refs(self, value: Any) -> Any:
        """As ``called``, with the number of each row for its name."""
        raise NotImplementedError

    def numbered(self, value: Any) -> Stored:
        return cells.stored(self.kind.write(self.refs(value)))

    def of(self, product: Product, value: Any) -> Any:
        """What *product* has where *value* would go."""
        raise NotImplementedError

    def holds(self, product: Product, value: Any) -> bool:
        return self.of(product, value) == value

    def value(self, kept: Stored) -> Any:
        return self.find(self.kind.read(kept))

    def stored(self, value: Any) -> Stored:
        return cells.stored(self.kind.write(self.called(value)))

    def put(self, product: Product, value: Any) -> None:
        """Set it on *product*, where the product itself holds it."""

    def write(self, product: Product, value: Any) -> None:
        """Write it, where it is rows of its own."""


class Category(Relation):
    kind = cells.PATH
    saves = ("category",)

    def find(self, read: Sequence[Name]) -> Found | None:
        return self.known.category(read)

    def called(self, value: Found | None) -> list[Name]:
        if value is None:
            return []
        if isinstance(value, str):
            return cells.PATH.read(value)
        return self.known.shared.path(value)

    def refs(self, value: int | None) -> list[Name]:
        return [] if value is None else [Ref(value)]

    def of(self, product: Product, value: Any) -> int | None:
        return product.category_id

    def put(self, product: Product, value: Any) -> None:
        product.category_id = value


class Brand(Relation):
    kind = cells.NAME_OR_NUMBER
    saves = ("brand",)

    def find(self, read: Name) -> Found | None:
        return self.known.brand(read)

    def called(self, value: Found | None) -> Name | None:
        if value is None:
            return None
        return _called(self.known.shared.brands, value)

    def refs(self, value: int | None) -> Name | None:
        return None if value is None else Ref(value)

    def of(self, product: Product, value: Any) -> int | None:
        return product.brand_id

    def put(self, product: Product, value: Any) -> None:
        product.brand_id = value


class Group(Relation):
    kind = cells.NAME_OR_NUMBER
    saves = ("variant_group",)

    def find(self, read: Name) -> Found | None:
        return self.known.group(read)

    def called(self, value: Found | None) -> Name | None:
        return Ref(value) if isinstance(value, int) else value

    def of(self, product: Product, value: Any) -> int | None:
        return product.variant_group_id

    def put(self, product: Product, value: Any) -> None:
        product.variant_group_id = value


class Tags(Relation):
    """The cell is the whole set."""

    kind = cells.NAMES

    def find(self, read: Sequence[Name]) -> tuple[Found, ...]:
        return self.known.tags(read)

    def called(self, value: Iterable[Found]) -> list[Name]:
        return [_called(self.known.shared.tags, tag) for tag in value]

    def refs(self, value: Iterable[int]) -> list[Name]:
        return [Ref(tag) for tag in value]

    def of(self, product: Product, value: Any) -> tuple[Found, ...]:
        return _in_order(
            {item.tag_id for item in product.tags.all()},
            self.known.shared.tags,
        )

    def write(self, product: Product, value: Sequence[int]) -> None:
        held = {item.tag_id for item in product.tags.all()}
        product.tags.filter(tag_id__in=held.difference(value)).delete()
        for tag_id in value:
            if tag_id not in held:
                product.tags.create(tag_id=tag_id)


class Attributes(Relation):
    """The attributes the cell names get exactly its values and the others
    stay. A value that names none is every attribute, emptied."""

    kind = cells.ATTRIBUTES

    def find(
        self, read: Iterable[tuple[Name, Sequence[Name]]]
    ) -> tuple[tuple[Found, tuple[Found, ...]], ...]:
        return self.known.attributes(read)

    def called(
        self, value: Iterable[tuple[Found, Iterable[Found]]]
    ) -> list[tuple[Name, list[Name]]]:
        return self.known.attribute_names(value)

    def refs(
        self, value: Iterable[tuple[Found, Iterable[int]]]
    ) -> list[tuple[Name, list[Name]]]:
        # One that is to be made has no number yet, and no value here.
        return [
            (
                Ref(attribute) if isinstance(attribute, int) else attribute,
                [Ref(each) for each in values],
            )
            for attribute, values in value
        ]

    def of(
        self, product: Product, value: Collection[tuple[Found, Any]]
    ) -> tuple[tuple[Found, tuple[Found, ...]], ...]:
        held = {
            attribute_id: tuple(value_ids)
            for attribute_id, value_ids in self.known.shared.grouped(
                link.attribute_value_id
                for link in product.product_attributes.all()
            )
        }
        if not value:
            return tuple(held.items())
        return tuple(
            (attribute, held.get(attribute, ()))
            if isinstance(attribute, int)
            else (attribute, ())
            for attribute, _values in value
        )

    def write(self, product: Product, value: Any) -> None:
        held = {pk for _of, ids in self.of(product, value) for pk in ids}
        wanted = {pk for _of, ids in value for pk in ids}
        product.product_attributes.filter(
            attribute_value_id__in=held - wanted
        ).delete()
        for pk in sorted(wanted - held):
            ProductAttribute.objects.create(
                product=product, attribute_value_id=pk
            )


def highlight_texts(
    rows: Iterable[ProductHighlight], language: str
) -> tuple[str, ...]:
    """The highlights in *language*, each at its place in the list, without
    the empty places at its end."""
    return _to_the_last([translated(row, "text", language) for row in rows])


def _to_the_last(texts: Iterable[str]) -> tuple[str, ...]:
    texts = [cells.tidy(text) for text in texts]
    while texts and not texts[-1]:
        texts.pop()
    return tuple(texts)


class Highlights(Relation):
    """The texts of one language; the n-th is the n-th of every language."""

    kind = cells.ITEMS

    @property
    def language(self) -> str:
        return self.key.removeprefix("highlights_")

    def find(self, read: Sequence[str]) -> tuple[str, ...]:
        return _to_the_last(read)

    def called(self, value: Sequence[str]) -> list[str]:
        return list(value)

    def of(self, product: Product, value: Any) -> tuple[str, ...]:
        return highlight_texts(_highlights(product), self.language)

    def write(self, product: Product, value: Sequence[str]) -> None:
        rows = _highlights(product)
        rows += [
            ProductHighlight(product=product) for _new in value[len(rows) :]
        ]
        for place, row in enumerate(rows):
            text = value[place] if place < len(value) else ""
            has = row.pk and row.has_translation(self.language)
            if not text and has:
                row.delete_translation(self.language)
            elif row.pk is None or (
                text and text != translated(row, "text", self.language)
            ):
                if text:
                    row.set_current_language(self.language)
                    row.text = text
                row.save()


def _highlights(product: Product) -> list[ProductHighlight]:
    return sorted(
        product.highlights.all(),
        key=lambda row: (row.sort_order or 0, row.pk),
    )


def drop_empty_highlights(product: Product) -> None:
    """Delete the highlights left without a text in any language, the last
    one first: a delete numbers those after it again."""
    for row in (
        ProductHighlight.objects.filter(product=product)
        .exclude(translations__text__gt="")
        .order_by("-sort_order", "-pk")
    ):
        row.delete()
