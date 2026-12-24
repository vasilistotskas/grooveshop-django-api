"""The products of an export, read a chunk at a time.

A chunk costs the same few queries whatever it holds, and what products share
(categories, attributes, tags) is read once for the whole file.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from itertools import batched
from typing import Any

from django.db.models import Prefetch
from parler.models import TranslatableModel

from core.utils.i18n import store_language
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


def _name(row: TranslatableModel, field: str, language: str) -> str:
    """The name *row* goes by in a file: the store's language, else any it
    has, else its id."""
    return (
        row.safe_translation_getter(
            field, language_code=language, any_language=True
        )
        or f"#{row.pk}"
    )


def translated(row: TranslatableModel, field: str, language: str) -> str:
    """*field* of *row* in *language* and no other, from its prefetched
    translations."""
    return next(
        (
            getattr(text, field) or ""
            for text in row.translations.all()
            if text.language_code == language
        ),
        "",
    )


class Ordered[T](dict[int, T]):
    """Rows by id, in the order the store shows them."""

    def __init__(self, rows: Iterable[tuple[int, T]]) -> None:
        super().__init__(rows)
        self.place = {pk: place for place, pk in enumerate(self)}


def _in_order(ids: Iterable[int], rows: Ordered[Any]) -> list[int]:
    """Those of *ids* that are in *rows*, in its order."""
    return sorted(rows.keys() & set(ids), key=rows.place.__getitem__)


@dataclass(frozen=True)
class Shared:
    """What the products name."""

    categories: dict[int, list[str]]
    attributes: Ordered[str]
    #: Value id to (attribute id, value).
    values: Ordered[tuple[int, str]]
    tags: Ordered[str]

    @classmethod
    def load(cls) -> Shared:
        # The store's language, not the reader's: the import finds a category
        # by the name written here, whoever asked for the file.
        language = store_language()

        def named(queryset) -> list:
            return list(queryset.prefetch_related("translations"))

        paths: dict[int, list[str]] = {}
        # A tree's rows in ``lft`` order: a parent comes before its children.
        for category in named(
            ProductCategory.objects.order_by("tree_id", "lft")
        ):
            paths[category.pk] = [
                *paths.get(category.parent_id, []),
                _name(category, "name", language),
            ]
        return cls(
            categories=paths,
            attributes=Ordered(
                (row.pk, _name(row, "name", language))
                for row in named(Attribute.objects.order_by("sort_order", "pk"))
            ),
            values=Ordered(
                (row.pk, (row.attribute_id, _name(row, "value", language)))
                for row in named(
                    AttributeValue.objects.order_by("sort_order", "pk")
                )
            ),
            tags=Ordered(
                (row.pk, _name(row, "label", language))
                for row in named(Tag.objects.order_by("sort_order", "pk"))
            ),
        )

    def grouped(self, value_ids: Iterable[int]) -> list[tuple[str, list[str]]]:
        """The values of *value_ids* under their attributes."""
        groups: dict[int, list[str]] = defaultdict(list)
        for value_id in _in_order(value_ids, self.values):
            attribute_id, value = self.values[value_id]
            groups[attribute_id].append(value)
        return [
            (self.attributes[attribute_id], groups[attribute_id])
            for attribute_id in _in_order(groups, self.attributes)
        ]


def brand_names() -> list[str]:
    return list(Brand.objects.order_by("name").values_list("name", flat=True))


def vat_rates() -> list[Decimal]:
    return list(
        Vat.objects.order_by("-value")
        .values_list("value", flat=True)
        .distinct()
    )


#: For reading a product's own columns alone, none that names another row.
NOTHING_SHARED = Shared({}, Ordered([]), Ordered([]), Ordered([]))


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
    def category(self) -> list[str]:
        return self.shared.categories.get(self.product.category_id, [])

    @property
    def attributes(self) -> list[tuple[str, list[str]]]:
        return self.shared.grouped(
            link.attribute_value_id
            for link in self.product.product_attributes.all()
        )

    @property
    def tags(self) -> list[str]:
        mine = (item.tag_id for item in self.product.tags.all())
        return [
            self.shared.tags[tag] for tag in _in_order(mine, self.shared.tags)
        ]


def _products(ids: Sequence[int]) -> Iterable[Product]:
    return (
        Product.objects.exclude_deleted()
        .filter(pk__in=ids)
        .select_related("brand", "vat", "variant_group")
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
        yield [Row(product, shared) for product in _products(chunk)]
