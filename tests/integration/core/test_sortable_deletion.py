"""What a deletion leaves of an ordering, and of a tree: one row by itself,
one read before its siblings moved, and many at once from the admin's list."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from blog.factories.category import BlogCategoryFactory
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.category import ProductCategoryFactory
from product.models.attribute_value import AttributeValue
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.ordering import assert_no_gap, assert_tree_is_whole
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db

CATEGORIES = pytest.mark.parametrize(
    "factory", [ProductCategoryFactory, BlogCategoryFactory]
)


def positions(rows: list[Any]) -> list[int | None]:
    """Where each of *rows* stands now; None for one that is gone."""
    stored = dict(
        type(rows[0]).objects.values_list("pk", "sort_order").order_by("pk")
    )
    return [stored.get(row.pk) for row in rows]


def pks(rows: list[Any]) -> list[int]:
    """A deletion takes the key off the instance."""
    return [row.pk for row in rows]


class TestOneRow:
    def test_read_before_another_went(self):
        tags = [TagFactory() for _ in range(4)]
        older_page = Tag.objects.get(pk=tags[2].pk)

        Tag.objects.get(pk=tags[0].pk).delete()
        older_page.delete()

        assert positions(tags) == [None, 0, None, 1]

    def test_read_before_it_got_another_parent(self):
        old, new = AttributeFactory(), AttributeFactory()
        stayed = [AttributeValueFactory(attribute=old) for _ in range(3)]
        there = [AttributeValueFactory(attribute=new) for _ in range(3)]
        older_page = AttributeValue.objects.get(pk=stayed[0].pk)
        # It takes the place of the second there.
        AttributeValue.objects.filter(pk=there[1].pk).delete()
        AttributeValue.objects.filter(pk=stayed[0].pk).update(
            attribute=new, sort_order=1
        )

        older_page.delete()

        assert positions(stayed) == [None, 1, 2]
        assert positions(there) == [0, None, 1]

    @CATEGORIES
    def test_what_is_below_the_siblings_stays(self, factory):
        first, second = factory(), factory()
        below = [factory(parent=second) for _ in range(3)]

        first.delete()

        assert positions([second, *below]) == [0, 0, 1, 2]
        assert_tree_is_whole(factory._meta.model)


def family(factory: Any) -> list[Any]:
    """Three categories; the first and the last have three children each, and
    the first of these two of their own."""
    roots = [factory() for _ in range(3)]
    children = [
        factory(parent=root) for root in (roots[0], roots[2]) for _ in range(3)
    ]
    grandchildren = [factory(parent=children[0]) for _ in range(2)]
    return [*roots, *children, *grandchildren]


def tags(_factory: Any) -> list[Any]:
    return [TagFactory() for _ in range(9)]


def values(_factory: Any) -> list[Any]:
    """Of three attributes, three each."""
    return [
        AttributeValueFactory(attribute=attribute)
        for attribute in [AttributeFactory() for _ in range(3)]
        for _ in range(3)
    ]


def tree_of(rows: list[Any]) -> list[tuple[Any, ...]]:
    """The place of each row that is left, by its number in *rows*."""
    model = type(rows[0])
    columns = ["sort_order"]
    if hasattr(model, "tree_id"):
        columns += ["level", "lft", "rght"]
    stored = {
        pk: tuple(rest)
        for pk, *rest in model.objects.values_list("pk", *columns)
    }
    return [(i, stored.get(row.pk)) for i, row in enumerate(rows)]


KINDS = pytest.mark.parametrize(
    ("build", "factory", "scope"),
    [
        (family, ProductCategoryFactory, ["parent_id"]),
        (family, BlogCategoryFactory, ["parent_id"]),
        (tags, None, []),
        (values, None, ["attribute_id"]),
    ],
    ids=["product-categories", "blog-categories", "tags", "values"],
)


def from_the_list(rows: list[Any]) -> None:
    """Tick *rows* in the admin's list and confirm "Delete selected"."""
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    meta = rows[0]._meta
    response = client.post(
        reverse(f"admin:{meta.app_label}_{meta.model_name}_changelist"),
        {
            "action": "delete_selected",
            "post": "yes",
            ACTION_CHECKBOX_NAME: pks(rows),
        },
    )
    assert response.status_code == 302, response.content


class TestManyFromTheList:
    @KINDS
    @pytest.mark.parametrize(
        "which",
        # Siblings beside each other and apart; a child of a row that goes
        # too; every child of one.
        [[0, 1], [2, 4, 8], [0, 3, 5], [3, 4, 5]],
        ids=str,
    )
    def test_as_if_one_after_the_other(self, build, factory, scope, which):
        singly, together = build(factory), None
        model = type(singly[0])
        for i in which:
            row = model.objects.filter(pk=singly[i].pk).first()
            if row is not None:
                row.delete()
        wanted = tree_of(singly)
        model.objects.filter(pk__in=pks(singly)).delete()

        together = build(factory)
        from_the_list([together[i] for i in which])

        assert tree_of(together) == wanted
        assert_no_gap(model, *scope)
        if "level" in {each.name for each in model._meta.concrete_fields}:
            assert_tree_is_whole(model)

    @pytest.mark.parametrize("extra", [0, 6])
    def test_the_queries_do_not_grow_with_the_rows(self, extra):
        rows = [TagFactory() for _ in range(3 + extra)]
        going = Tag.objects.filter(pk__in=pks(rows[1:]))

        with CaptureQueriesContext(
            connection,
        ) as queries:
            Tag.delete_rows(going)

        moves = [q for q in queries if q["sql"].startswith("UPDATE")]
        assert len(moves) == 1
        assert len(queries) == self.queries_of_two()

    @staticmethod
    def queries_of_two() -> int:
        rows = [TagFactory() for _ in range(2)]
        with CaptureQueriesContext(connection) as queries:
            Tag.delete_rows(Tag.objects.filter(pk__in=pks(rows)))
        return len(queries)
