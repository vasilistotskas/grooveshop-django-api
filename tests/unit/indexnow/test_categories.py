"""A category page that came, went, moved or changed is queued for the next
IndexNow notification, with the pages of the branch under it; a change of
order alone is not."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from blog.factories.category import BlogCategoryFactory
from indexnow.models import PendingUrl
from product.factories.category import ProductCategoryFactory
from product.models.category import ProductCategory
from tests.unit.indexnow.conftest import setting_reader

pytestmark = pytest.mark.django_db


def queued() -> set[str]:
    return set(PendingUrl.objects.values_list("path", flat=True))


def paths(*categories) -> set[str]:
    return {category.storefront_path for category in categories}


@pytest.fixture
def branch(indexnow_on):
    """root > child > leaf, with a hidden child of the root and its leaf."""

    def make(parent=None, active=True) -> ProductCategory:
        return ProductCategoryFactory(parent=parent, active=active)

    root = make()
    child = make(root)
    leaf = make(child)
    hidden = make(root, active=False)
    under_hidden = make(hidden)
    PendingUrl.objects.all().delete()
    return [
        ProductCategory.objects.get(pk=row.pk)
        for row in (root, child, leaf, hidden, under_hidden)
    ]


class TestProductCategory:
    def test_a_new_one_is_queued(self, indexnow_on):
        category = ProductCategoryFactory(parent=None, active=True)

        assert queued() == {f"/products/category/{category.id}/{category.slug}"}

    def test_a_hidden_one_is_not(self, indexnow_on):
        ProductCategoryFactory(parent=None, active=False)

        assert queued() == set()

    def test_nor_is_one_under_a_hidden_one(self, branch):
        *_, under_hidden = branch

        under_hidden.slug = "still-hidden"
        under_hidden.save()
        under_hidden.translations.first().save()

        assert queued() == set()

    def test_a_translation_queues_its_page(self, branch):
        _root, child, *_ = branch
        text = child.translations.first()
        text.description = "New text"
        text.save()

        assert queued() == paths(child)

    def test_switching_one_off_and_on_queues_its_branch(self, branch):
        root, child, leaf, _hidden, _under_hidden = branch

        for active in (False, True):
            PendingUrl.objects.all().delete()
            root.active = active
            root.save()

            assert queued() == paths(root, child, leaf)

    def test_moving_a_branch_under_a_hidden_one_queues_it(self, branch):
        _root, child, leaf, hidden, _under_hidden = branch
        child.parent = hidden
        child.save()

        assert queued() == paths(child, leaf)

    def test_moving_a_hidden_branch_into_the_open_queues_it(self, branch):
        root, _child, _leaf, _hidden, under_hidden = branch
        under_hidden.parent = root
        under_hidden.save()

        assert queued() == paths(under_hidden)

    def test_moving_a_branch_to_another_tree(self, branch):
        """mptt moves the rows itself before the save: within a tree (above),
        into another one, and out to a root of its own."""
        _root, child, leaf, *_ = branch
        closed = ProductCategoryFactory(parent=None, active=False)
        for parent in (closed, None):
            PendingUrl.objects.all().delete()
            child.parent = parent
            child.save()

            assert queued() == paths(child, leaf)

    def test_a_renamed_one_is_queued_under_both_addresses(self, branch):
        _root, child, *_ = branch
        old = child.storefront_path
        child.slug = "a-new-name"
        child.save()

        assert queued() == {old, *paths(child)}

    def test_a_deleted_branch_is_queued(self, branch):
        root, child, leaf, *_ = branch
        expected = paths(root, child, leaf)
        root.delete()

        assert queued() == expected

    @pytest.mark.parametrize("children", [1, 6])
    @pytest.mark.parametrize("at_once", ["a branch", "a queryset"])
    def test_a_delete_reads_the_pages_once(
        self, indexnow_on, children, at_once
    ):
        """However many categories go: read per category, deleting a branch
        cost the square of its size."""
        root = ProductCategoryFactory(parent=None, active=True)
        rows = [
            root,
            *(
                ProductCategoryFactory(parent=root, active=True)
                for _ in range(children)
            ),
        ]
        expected = paths(*rows)
        PendingUrl.objects.all().delete()
        doomed = (
            ProductCategory.objects.get(pk=root.pk)
            if at_once == "a branch"
            else ProductCategory.objects.filter(pk__in=[r.pk for r in rows])
        )

        with CaptureQueriesContext(connection) as queries:
            doomed.delete()

        table = f'FROM "{ProductCategory._meta.db_table}"'
        statements = [query["sql"] for query in queries]
        assert queued() == expected
        assert {
            "reads of every category": sum(
                sql.startswith("SELECT") and sql.endswith(table)
                for sql in statements
            ),
            "writes to the queue": sum(
                f'INTO "{PendingUrl._meta.db_table}"' in sql
                for sql in statements
            ),
        } == {"reads of every category": 1, "writes to the queue": 1}

    def test_a_queryset_deleted_again_reads_the_pages_again(self, indexnow_on):
        everything = ProductCategory.objects.all()
        ProductCategoryFactory(parent=None, active=True)
        everything.delete()
        later = ProductCategoryFactory(parent=None, active=True)
        PendingUrl.objects.all().delete()
        everything.delete()

        assert queued() == paths(later)

    def test_a_delete_that_failed_leaves_nothing_behind(self, branch):
        """Its transaction is undone; the next delete of the same object reads
        the addresses of its own time."""
        _root, _child, leaf, *_ = branch
        with (
            patch(
                "django.db.models.sql.DeleteQuery.delete_batch",
                side_effect=DatabaseError("the database went away"),
            ),
            pytest.raises(DatabaseError),
        ):
            leaf.delete()
        leaf.slug = "a-new-name"
        leaf.save()
        expected = paths(leaf)
        PendingUrl.objects.all().delete()
        leaf.delete()

        assert queued() == expected

    @pytest.mark.parametrize("update_fields", [None, ["sort_order"]])
    def test_a_change_of_order_queues_nothing(self, branch, update_fields):
        _root, child, *_ = branch
        child.sort_order += 5
        child.save(update_fields=update_fields)

        assert queued() == set()

    def test_nothing_is_queued_while_it_is_off(self, store):
        category = ProductCategoryFactory(parent=None, active=True)
        category.save()
        category.delete()

        assert queued() == set()


class TestBlogCategory:
    def test_its_life_is_queued(self, indexnow_on):
        category = BlogCategoryFactory(parent=None)
        old = f"/blog/category/{category.id}/{category.slug}"
        assert queued() == {old}

        PendingUrl.objects.all().delete()
        category.slug = "a-new-name"
        category.save()
        new = f"/blog/category/{category.id}/a-new-name"
        assert queued() == {old, new}

        PendingUrl.objects.all().delete()
        translation = category.translations.first()
        assert translation is not None
        translation.save()
        assert queued() == {new}

        PendingUrl.objects.all().delete()
        category.delete()
        assert queued() == {new}

    def test_a_change_of_order_queues_nothing(self, indexnow_on):
        category = BlogCategoryFactory(parent=None)
        PendingUrl.objects.all().delete()
        category.sort_order += 5
        category.save()

        assert queued() == set()

    def test_nothing_is_queued_while_the_blog_is_off(self, store):
        store.blog_enabled = False
        with patch(
            "extra_settings.models.Setting.get",
            side_effect=setting_reader(INDEXNOW_ENABLED=True),
        ):
            BlogCategoryFactory(parent=None)

        assert queued() == set()
