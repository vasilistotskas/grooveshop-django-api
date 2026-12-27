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

from admin.base import AlreadyGone
from admin.platform_site import platform_admin_site
from blog.factories.category import BlogCategoryFactory
from core.models import keeping_order
from country.factories import CountryFactory
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.category import ProductCategoryFactory
from product.models.attribute_value import AttributeValue
from region.admin import RegionAdmin
from region.factories import RegionFactory
from region.models import Region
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

    def test_one_statement_closes_the_gaps_of_many(self):
        def statements(count: int) -> list[str]:
            rows = [TagFactory() for _ in range(count + 1)]
            with CaptureQueriesContext(connection) as queries:
                with keeping_order(
                    Tag.objects.filter(pk__in=pks(rows[1:]))
                ) as going:
                    going.delete()
            return [query["sql"].split()[0] for query in queries]

        few, many = statements(2), statements(8)

        assert many == few
        assert few.count("UPDATE") == 1


class TestARegion:
    """A region has its place within its country. The platform deletes it past
    its own ``delete()`` (``tenant.deletion``)."""

    @pytest.fixture
    def regions(self) -> list[list[Region]]:
        return [
            [RegionFactory(country=country) for _ in range(4)]
            for country in [CountryFactory(num_regions=0) for _ in range(2)]
        ]

    def test_a_new_one_comes_last_in_its_country(self, regions):
        assert [positions(each) for each in regions] == [[0, 1, 2, 3]] * 2

    @pytest.mark.parametrize("by_itself", [True, False])
    def test_only_its_country_moves_up(self, regions, by_itself):
        here, there = regions
        admin = RegionAdmin(Region, platform_admin_site)

        if by_itself:
            admin.delete_model(None, there[1])
        else:
            admin.delete_queryset(
                None, Region.objects.filter(pk__in=pks(there[1:3]))
            )

        assert positions(here) == [0, 1, 2, 3]
        assert positions(there) == (
            [0, None, 1, 2] if by_itself else [0, None, None, 1]
        )

    def test_one_that_is_gone(self, regions):
        admin = RegionAdmin(Region, platform_admin_site)
        older_page = Region.objects.get(pk=regions[0][1].pk)
        admin.delete_model(None, regions[0][1])

        with pytest.raises(AlreadyGone):
            admin.delete_model(None, older_page)

        assert positions(regions[0]) == [0, None, 1, 2]
