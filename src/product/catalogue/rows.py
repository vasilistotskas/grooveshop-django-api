"""The products of an export, read a chunk at a time.

A chunk costs the same few queries whatever it holds, and what products share
(categories, attributes, tags) is read once for the whole file, and again only
when a product names something added since.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cached_property
from itertools import batched
from typing import Any

from django.conf import settings
from django.db.models import Prefetch
from parler.models import TranslatableModel

from core.utils.i18n import store_language
from core.utils.translations import translation_rows
from product.catalogue import cells
from product.catalogue.cells import Name, Ref
from product.catalogue.names import Names
from product.managers.image import ORDERED_IMAGES
from product.models.attribute import Attribute
from product.models.attribute_value import AttributeValue
from product.models.brand import Brand
from product.models.category import ProductCategory
from product.models.highlight import ProductHighlight
from product.models.image import ProductImage
from product.models.product import Product
from tag.models.tag import Tag
from vat.models import Vat

#: Products read, written and counted at a time.
CHUNK = 500


def translated(row: TranslatableModel, field: str, language: str) -> str:
    """*field* of *row* in *language* and no other, from its prefetched
    translations."""
    return next(
        (
            getattr(text, field) or ""
            for text in translation_rows(row).all()
            if text.language_code == language
        ),
        "",
    )


def languages() -> list[str]:
    """The store's language, then the others. Never the reader's: the import
    finds a category by the name written here, whoever asked for the file."""
    store = store_language()
    return [
        store,
        *(code for code, _name in settings.LANGUAGES if code != store),
    ]


@dataclass
class Shared:
    """What the products name."""

    #: Each by its whole path, as ``cells.PATH`` writes it.
    categories: Names = field(default_factory=Names)
    #: The id of a category, or ``None`` for the top, to those right under it.
    under: dict[int | None, Names] = field(default_factory=dict)
    brands: Names = field(default_factory=Names)
    attributes: Names = field(default_factory=Names)
    #: Attribute id to its values.
    values: dict[int, Names] = field(default_factory=dict)
    #: Value id to its attribute's.
    attribute_of: dict[int, int] = field(default_factory=dict)
    tags: Names = field(default_factory=Names)

    @classmethod
    def load(cls) -> Shared:
        codes = languages()

        def named(queryset, name: str) -> Iterator[tuple[Any, list[str]]]:
            for row in queryset.prefetch_related("translations"):
                yield row, [translated(row, name, code) for code in codes]

        # Before the attributes, so that each value finds its own there.
        values: dict[int, list[tuple[int, list[str]]]] = defaultdict(list)
        attribute_of: dict[int, int] = {}
        for row, names in named(
            AttributeValue.objects.order_by("sort_order", "pk"), "value"
        ):
            values[row.attribute_id].append((row.pk, names))
            attribute_of[row.pk] = row.attribute_id
        # In ``lft`` order: a parent comes before its children.
        categories = list(
            named(ProductCategory.objects.order_by("tree_id", "lft"), "name")
        )
        under: dict[int | None, list[tuple[int, list[str]]]] = defaultdict(list)
        for row, names in categories:
            under[row.parent_id].append((row.pk, names))
        return cls(
            categories=Names(_paths(categories)),
            under={pk: Names(rows) for pk, rows in under.items()},
            brands=Names(
                (
                    (pk, [name])
                    for pk, name in Brand.objects.order_by("name").values_list(
                        "pk", "name"
                    )
                ),
                any_case=True,
            ),
            attributes=Names(
                (row.pk, names)
                for row, names in named(
                    Attribute.objects.order_by("sort_order", "pk"), "name"
                )
            ),
            values={pk: Names(rows) for pk, rows in values.items()},
            attribute_of=attribute_of,
            tags=Names(
                (row.pk, names)
                for row, names in named(
                    Tag.objects.order_by("sort_order", "pk"), "label"
                )
            ),
        )

    def _has_all_of(self, product: Product) -> bool:
        return (
            (
                product.category_id is None
                or product.category_id in self.categories
            )
            and (product.brand_id is None or product.brand_id in self.brands)
            and all(
                link.attribute_value_id in self.attribute_of
                for link in product.product_attributes.all()
            )
            and all(item.tag_id in self.tags for item in product.tags.all())
        )

    def follow(self, products: Iterable[Product]) -> None:
        """Read the names again when one of *products* has something added
        since: the file would leave it out."""
        if not all(self._has_all_of(product) for product in products):
            vars(self).update(vars(self.load()))

    def grouped(self, value_ids: Iterable[int]) -> list[tuple[int, list[int]]]:
        """The values of *value_ids* under their attributes, each in the
        store's order."""
        groups: dict[int, list[int]] = defaultdict(list)
        for value_id in value_ids:
            if (attribute_id := self.attribute_of.get(value_id)) is not None:
                groups[attribute_id].append(value_id)
        return [
            (pk, self.values[pk].in_order(groups[pk]))
            for pk in self.attributes.in_order(groups)
        ]

    def near_path(self, levels: Iterable[str]) -> str:
        """The path of the category that *levels* name when each may be in
        another language than the one before, or differ in its accents or its
        letter case; ``""`` when there is none, or more than one."""
        found: int | None = None
        for label in levels:
            names = self.under.get(found)
            alike = names.alike(label) if names else []
            if len(alike) != 1:
                return ""
            [found] = alike
        return "" if found is None else str(self.categories.shown(found))

    def path(self, category_id: int) -> list[Name]:
        written = self.categories.written(category_id)
        return (
            [written] if isinstance(written, Ref) else cells.PATH.read(written)
        )

    def named_attributes(
        self, groups: Iterable[tuple[int, Iterable[int]]]
    ) -> list[tuple[Name, list[Name]]]:
        return [
            (
                self.attributes.written(attribute_id),
                [self.values[attribute_id].written(pk) for pk in value_ids],
            )
            for attribute_id, value_ids in groups
        ]


def _paths(
    categories: Iterable[tuple[ProductCategory, list[str]]],
) -> Iterator[tuple[int, list[str]]]:
    """Each category with its path in every language. One without a name, or
    below one, has none."""
    paths: dict[int, list[list[str]]] = {}
    for category, names in categories:
        shown = next(filter(None, names), "")
        above = paths.get(category.parent_id, [[] for _name in names])
        nameless = not shown or (
            category.parent_id is not None and not all(above)
        )
        paths[category.pk] = [
            [] if nameless else [*parents, name or shown]
            for parents, name in zip(above, names, strict=True)
        ]
        yield (
            category.pk,
            [str(cells.PATH.write(path) or "") for path in paths[category.pk]],
        )


def vat_rates() -> list[Decimal]:
    return list(
        Vat.objects.order_by("-value")
        .values_list("value", flat=True)
        .distinct()
    )


#: For reading a product's own columns alone, none that names another row.
NOTHING_SHARED = Shared()


class Row:
    """One product, as the columns read it."""

    def __init__(self, product: Product, shared: Shared) -> None:
        self.product = product
        self.shared = shared

    @cached_property
    def images(self) -> list[ProductImage]:
        return list(self.product.images.all())

    @cached_property
    def highlights(self) -> list[ProductHighlight]:
        return list(self.product.highlights.all())

    def group_name(self, language: str) -> str:
        group = self.product.variant_group
        return translated(group, "name", language) if group else ""

    @property
    def category(self) -> list[Name]:
        pk = self.product.category_id
        if pk is None or pk not in self.shared.categories:
            return []
        return self.shared.path(pk)

    @property
    def brand(self) -> Name | None:
        pk = self.product.brand_id
        if pk is None or pk not in self.shared.brands:
            return None
        return self.shared.brands.written(pk)

    @property
    def variant_group(self) -> Ref | None:
        pk = self.product.variant_group_id
        return None if pk is None else Ref(pk)

    @property
    def attributes(self) -> list[tuple[Name, list[Name]]]:
        return self.shared.named_attributes(
            self.shared.grouped(
                link.attribute_value_id
                for link in self.product.product_attributes.all()
            )
        )

    @property
    def tags(self) -> list[Name]:
        mine = (item.tag_id for item in self.product.tags.all())
        return [
            self.shared.tags.written(pk)
            for pk in self.shared.tags.in_order(mine)
        ]


def _products(ids: Sequence[int]) -> Iterable[Product]:
    return (
        Product.objects.exclude_deleted()
        .filter(pk__in=ids)
        .select_related("vat", "variant_group")
        .prefetch_related(
            "translations",
            "variant_group__translations",
            Prefetch(
                "images",
                ProductImage.objects.order_by(*ORDERED_IMAGES).prefetch_related(
                    "translations"
                ),
            ),
            Prefetch(
                "highlights",
                ProductHighlight.objects.order_by(
                    "sort_order", "pk"
                ).prefetch_related("translations"),
            ),
            "product_attributes",
            "tags",
        )
        .order_by("pk")
    )


def rows(ids: Sequence[int], shared: Shared) -> Iterator[list[Row]]:
    """The products of *ids* that still exist, a chunk at a time."""
    for chunk in batched(sorted(ids), CHUNK):
        products = list(_products(chunk))
        shared.follow(products)
        yield [Row(product, shared) for product in products]
