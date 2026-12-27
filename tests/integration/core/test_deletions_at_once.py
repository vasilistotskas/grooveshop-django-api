"""Two deletions of sortable rows in the same instant, on two connections.

Each closes the gap it leaves among its siblings, and a category the one in
its tree too, so each writes rows that the other deletes. Whichever comes
first, neither fails, the row goes once, and the order and the tree are whole.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from blog.factories.category import BlogCategoryFactory
from product.enum.category import CategoryImageTypeEnum
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.category import ProductCategoryFactory
from product.factories.category_image import ProductCategoryImageFactory
from product.factories.image import ProductImageFactory
from product.factories.product import ProductFactory
from product.models.product import Product
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tests.utils.concurrency import race_each
from tests.utils.ordering import assert_no_gap, assert_tree_is_whole

pytestmark = pytest.mark.django_db(transaction=True)

#: The threads meet at another point of the deletions each time.
ROUNDS = 3


def delete_at_once(*rows: Any) -> list[bool]:
    """Delete *rows*, each as its own page read it; whether each deletion
    found its row."""
    loaded = [type(row)._base_manager.get(pk=row.pk) for row in rows]
    answers, failures = race_each(*[row.delete for row in loaded])
    assert failures == []
    return sorted(bool(deleted) for deleted, _each in answers)


CATEGORIES = pytest.mark.parametrize(
    "factory", [ProductCategoryFactory, BlogCategoryFactory]
)


def branch(factory: Any) -> dict[str, Any]:
    """Three categories, the second with three children, the second of them
    with three of its own."""
    _first, top, _last = (factory() for _ in range(3))
    older, child, younger = (factory(parent=top) for _ in range(3))
    _one, grandchild, _three = (factory(parent=child) for _ in range(3))
    return {
        "top": top,
        "older": older,
        "child": child,
        "younger": younger,
        "grandchild": grandchild,
    }


@CATEGORIES
@pytest.mark.parametrize(
    "names",
    [
        ("child", "top"),
        ("grandchild", "top"),
        ("child", "older"),
        ("child", "younger"),
        ("grandchild", "younger"),
        ("child", "child"),
    ],
    ids="-and-".join,
)
def test_two_categories(factory, names):
    model = factory._meta.model
    for _ in range(ROUNDS):
        made = branch(factory)
        rows = [made[name] for name in names]

        found = delete_at_once(*rows)

        # A category that went with its parent is already gone, unless its
        # own deletion came first.
        if names == ("child", "child"):
            assert found == [False, True]
        assert found[-1]
        assert not model.objects.filter(pk__in=[r.pk for r in rows]).exists()
        assert_no_gap(model, "parent_id")
        assert_tree_is_whole(model)


def test_two_tags():
    for _ in range(ROUNDS):
        tags = [TagFactory() for _ in range(4)]

        assert delete_at_once(tags[1], tags[2]) == [True, True]

        assert not Tag.objects.filter(pk__in=[tags[1].pk, tags[2].pk]).exists()
        assert_no_gap(Tag)


def test_one_tag_twice():
    for _ in range(ROUNDS):
        tags = [TagFactory() for _ in range(4)]

        assert delete_at_once(tags[1], tags[1]) == [False, True]

        assert not Tag.objects.filter(pk=tags[1].pk).exists()
        assert_no_gap(Tag)


def _photos() -> tuple[list[Any], Callable[[], Any]]:
    product = ProductFactory(num_images=0, num_reviews=0)
    return [ProductImageFactory(product=product) for _ in range(4)], (
        # A product's own ``delete()`` only marks it.
        Product.objects.filter(pk=product.pk).hard_delete
    )


def _values() -> tuple[list[Any], Callable[[], Any]]:
    # Among others, so its deletion writes their rows.
    attribute = [AttributeFactory() for _ in range(3)][1]
    return [
        AttributeValueFactory(attribute=attribute) for _ in range(4)
    ], attribute.delete


def _category_photos() -> tuple[list[Any], Callable[[], Any]]:
    category = [ProductCategoryFactory() for _ in range(3)][1]
    return [
        ProductCategoryImageFactory(category=category, image_type=kind)
        for kind in CategoryImageTypeEnum
    ], category.delete


OF_A_PARENT = pytest.mark.parametrize(
    ("build", "scope"),
    [
        (_photos, ["product_id"]),
        (_values, ["attribute_id"]),
        (_category_photos, ["category_id", "image_type"]),
    ],
)


@OF_A_PARENT
@pytest.mark.parametrize("second", [1, 2], ids=["itself", "a-sibling"])
def test_two_rows_of_one_parent(build, scope, second):
    for _ in range(ROUNDS):
        rows, _delete_parent = build()

        found = delete_at_once(rows[1], rows[second])

        assert found == [second != 1, True]
        assert_no_gap(type(rows[0]), *scope)


@OF_A_PARENT
@pytest.mark.parametrize("which", [0, 2])
def test_a_row_and_its_parent(build, scope, which):
    for _ in range(ROUNDS):
        rows, delete_parent = build()
        model = type(rows[0])

        _answers, failures = race_each(rows[which].delete, delete_parent)

        assert failures == []
        assert not model.objects.filter(pk__in=[r.pk for r in rows]).exists()
        assert_no_gap(model, *scope)
