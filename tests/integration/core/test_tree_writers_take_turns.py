"""Two writers of one tree at the same moment, on two connections.

Each writes the numbers of the other's rows (``core.models.TreeModel``). The
first here has written and not committed: the second waits for it, holds no row
meanwhile that the first may want, and then goes on from what it left.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework.test import APIClient

from blog.factories.category import BlogCategoryFactory
from blog.factories.comment import BlogCommentFactory
from blog.factories.post import BlogPostFactory
from blog.models.comment import BlogComment
from core.models import TreeModel
from product.factories.category import ProductCategoryFactory
from product.models.category import ProductCategory
from tag.factories.tag import TagFactory
from tag.models.tag import Tag
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import browser_posts
from tests.utils.concurrency import Worker, in_thread
from tests.utils.trees import assert_tree_is_whole
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

#: As long as one writer may wait for the other.
WAIT = 15

TREES = pytest.mark.parametrize(
    "factory",
    [ProductCategoryFactory, BlogCategoryFactory, BlogCommentFactory],
    ids=lambda factory: factory._meta.model.__name__,
)


def branch(factory: Any) -> dict[str, Any]:
    """Three nodes, the second with three below it, the second of them with
    three of its own; each as a page of its own read it."""
    _first, top, last = (factory(parent=None) for _ in range(3))
    older, child, younger = (factory(parent=top) for _ in range(3))
    _one, grandchild, _three = (factory(parent=child) for _ in range(3))
    named = {
        "top": top,
        "last": last,
        "older": older,
        "child": child,
        "younger": younger,
        "grandchild": grandchild,
    }
    return {
        name: type(row).objects.get(pk=row.pk) for name, row in named.items()
    }


def waits_with_nothing(worker: Worker, model: type[TreeModel]) -> None:
    assert worker.blocked_within(WAIT)
    # Raises at once for a row that the other session holds.
    list(model._base_manager.select_for_update(nowait=True))


@TREES
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("child", "top"),
        ("top", "child"),
        ("grandchild", "top"),
        ("top", "grandchild"),
        ("child", "older"),
        ("older", "child"),
        ("older", "older"),
    ],
)
def test_two_deletions(factory, first, second):
    model = factory._meta.model
    rows = branch(factory)
    pks = [rows[first].pk, rows[second].pk]
    again = model.objects.get(pk=pks[1])
    answers: list[tuple[int, dict[str, int]]] = []
    failures: list[BaseException] = []

    with transaction.atomic():
        rows[first].delete()
        other = in_thread(lambda: answers.append(again.delete()), failures)
        waits_with_nothing(other, model)
    other.finish(WAIT)

    assert failures == []
    went_with_the_first = first == second or first == "top"
    assert (answers == [(0, {})]) is went_with_the_first
    assert not model.objects.filter(pk__in=pks).exists()
    assert_tree_is_whole(model)


@TREES
def test_a_new_node_and_a_moved_one_beside_a_deletion(factory):
    model = factory._meta.model
    rows = branch(factory)
    rows["last"].parent = rows["younger"]
    failures: list[BaseException] = []

    def write() -> None:
        # Both know their parent from before the deletion.
        with transaction.atomic():
            rows["last"].save()
            model(
                parent=rows["top"],
                **({"slug": "new"} if hasattr(model, "slug") else {}),
            ).save()

    with transaction.atomic():
        model.objects.get(pk=rows["child"].pk).delete()
        other = in_thread(write, failures)
        waits_with_nothing(other, model)
    other.finish(WAIT)

    assert failures == []
    assert list(
        model.objects.filter(parent=rows["younger"]).values_list(
            "pk", flat=True
        )
    ) == [rows["last"].pk]
    assert_tree_is_whole(model)


def test_two_new_categories_get_two_places():
    parent = ProductCategoryFactory()
    failures: list[BaseException] = []
    new = [ProductCategory(parent=parent, slug=slug) for slug in ("a", "b")]

    with transaction.atomic():
        new[0].save()
        # It opens no transaction of its own.
        other = in_thread(new[1].save, failures)
        waits_with_nothing(other, ProductCategory)
    other.finish(WAIT)

    assert failures == []
    assert [category.sort_order for category in new] == [0, 1]
    assert_tree_is_whole(ProductCategory)


def test_a_save_that_moves_no_node_waits_for_nobody():
    category = branch(ProductCategoryFactory)["child"]
    category.active = False
    failures: list[BaseException] = []

    with transaction.atomic():
        ProductCategory.lock_tree()
        in_thread(category.save, failures).finish(WAIT)

    assert failures == []


def _through_the_api(category: ProductCategory, parent: Any) -> None:
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))
    response = client.patch(
        reverse("product-category-detail", args=[category.pk]),
        {"parent": parent.pk},
        format="json",
    )
    assert response.status_code == 200, response.content


def _through_its_page(category: ProductCategory, parent: Any) -> None:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    url = reverse("admin:product_productcategory_change", args=[category.pk])
    posts = {**browser_posts(client.get(url)), "parent": [str(parent.pk)]}
    response = client.post(url, posts)
    assert response.status_code == 302, response.context["errors"]


@pytest.mark.parametrize("move", [_through_the_api, _through_its_page])
def test_who_locks_the_row_first_waits_for_the_tree_before(move):
    rows = branch(ProductCategoryFactory)
    schema = connection.schema_name
    failures: list[BaseException] = []

    def run() -> None:
        with schema_context(schema):
            move(rows["child"], rows["last"])

    with transaction.atomic():
        # The tree alone: the deletion comes to the row next.
        ProductCategory.lock_tree()
        moving = in_thread(run, failures)
        waits_with_nothing(moving, ProductCategory)
        ProductCategory.objects.get(pk=rows["older"].pk).delete()
    moving.finish(WAIT)

    assert failures == []
    assert (
        ProductCategory.objects.get(pk=rows["child"].pk).parent
        == (rows["last"])
    )
    assert_tree_is_whole(ProductCategory)


def test_a_post_s_page_takes_its_comments_tree_before_a_comment():
    """Staff approve one comment and delete another on the post's page, while
    a reader's reply to the first has the tree and writes its parent."""
    post = BlogPostFactory(num_comments=0)
    approved, _deleted = (
        BlogCommentFactory(post=post, approved=False) for _ in range(2)
    )
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    url = reverse("admin:blog_blogpost_change", args=[post.pk])
    posts: dict[str, Any] = dict(browser_posts(client.get(url)))
    for i in range(2):
        first = posts[f"comments-{i}-id"] == [str(approved.pk)]
        posts[f"comments-{i}-{'approved' if first else 'DELETE'}"] = "on"
    schema = connection.schema_name
    failures: list[BaseException] = []

    def save() -> None:
        with schema_context(schema):
            response = client.post(url, posts)
            assert response.status_code == 302, response.context["errors"]

    with transaction.atomic():
        # As a reply does first.
        BlogComment.lock_tree()
        saving = in_thread(save, failures)
        waits_with_nothing(saving, BlogComment)
        reply = BlogComment(post=post, parent=approved)
        reply.save()
    saving.finish(WAIT)

    assert failures == []
    approved.refresh_from_db()
    assert approved.approved
    assert {*BlogComment.objects.values_list("pk", flat=True)} == {
        approved.pk,
        reply.pk,
    }
    assert_tree_is_whole(BlogComment)


class TestTwoMoves:
    """``put_in_order`` twice at once, as two people drag one list."""

    def test_the_second_goes_on_from_the_first(self):
        a, b, c, d = (TagFactory() for _ in range(4))
        failures: list[BaseException] = []

        with transaction.atomic():
            Tag.put_in_order([d.pk, c.pk, b.pk, a.pk])
            # By what it reads before the first commits, nothing to do.
            other = in_thread(lambda: Tag.put_in_order([a.pk, b.pk]), failures)
            assert other.blocked_within(WAIT), failures
        other.finish(WAIT)

        assert failures == []
        assert list(Tag.objects.all()) == [d, c, a, b]

    def test_a_move_of_categories_takes_the_tree_before_a_row(self):
        rows = [ProductCategoryFactory() for _ in range(3)]
        failures: list[BaseException] = []

        with transaction.atomic():
            ProductCategory.lock_tree()
            moving = in_thread(
                lambda: ProductCategory.put_in_order(
                    [row.pk for row in reversed(rows)]
                ),
                failures,
            )
            waits_with_nothing(moving, ProductCategory)
            ProductCategory.objects.get(pk=rows[1].pk).delete()
        moving.finish(WAIT)

        assert failures == []
        assert list(ProductCategory.objects.all()) == [rows[2], rows[0]]
        assert_tree_is_whole(ProductCategory)


class TestAnUnloadedField:
    """MPTT compares what a node had with what it has."""

    def test_a_place_that_was_not_loaded_has_not_changed(self):
        pk = branch(ProductCategoryFactory)["child"].pk
        category = ProductCategory.objects.defer("sort_order").get(pk=pk)
        category.slug = "another"
        failures: list[BaseException] = []

        with transaction.atomic():
            ProductCategory.lock_tree()
            in_thread(category.save, failures).finish(WAIT)

        assert failures == []
        assert ProductCategory.objects.get(pk=pk).slug == "another"

    def test_a_parent_that_was_not_writes_the_tree(self):
        pk = branch(ProductCategoryFactory)["child"].pk
        category = ProductCategory.objects.only("slug").get(pk=pk)
        category.slug = "another"
        failures: list[BaseException] = []

        with transaction.atomic():
            ProductCategory.lock_tree()
            other = in_thread(category.save, failures)
            waits_with_nothing(other, ProductCategory)
        other.finish(WAIT)

        assert failures == []
        assert_tree_is_whole(ProductCategory)
