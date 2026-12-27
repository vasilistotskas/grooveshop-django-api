"""A save of a change page takes its locks in the order other writers do.

The other writer holds the lock it takes first, and the page is saved. The
page must wait for that lock without holding its row, or the writer, which
wants the row next, and the page would wait for each other for ever.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework.test import APIClient

from admin.bulk import update_each
from agent.actions.blog import update_draft_post
from blog.enum import BlogPostLevel
from blog.factories.category import BlogCategoryFactory
from blog.factories.post import BlogPostFactory
from blog.factories.series import BlogSeriesFactory
from blog.models.post import BlogPost
from blog.models.series import BlogSeries
from core.models import SortableModel
from product.factories.attribute import AttributeFactory
from product.factories.attribute_value import AttributeValueFactory
from product.factories.category import ProductCategoryFactory
from redirects import services
from redirects.factories import RedirectFactory
from redirects.models import Redirect
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tenant.enum import TenantMembershipRole
from tenant.models import Tenant, UserTenantMembership
from tests.utils.admin_forms import browser_posts
from tests.utils.concurrency import in_thread
from tests.utils.staff import store_tenant
from user.factories import UserAccountFactory

pytestmark = pytest.mark.django_db(transaction=True)

WAIT = 15


def _hold(model, pk) -> None:
    model.objects.select_for_update().get(pk=pk)


def _a_post_and_its_series():
    series = BlogSeriesFactory()
    post = BlogPostFactory(series=series)
    return BlogPost, post.pk, lambda: _hold(BlogSeries, series.pk)


def _a_redirect():
    return Redirect, RedirectFactory().pk, services.lock


def _a_membership_and_its_store():
    tenant = store_tenant("lock_order")
    membership = UserTenantMembership.objects.create(
        user=UserAccountFactory(),
        tenant=tenant,
        role=TenantMembershipRole.STAFF,
    )
    return (
        UserTenantMembership,
        membership.pk,
        lambda: _hold(Tenant, tenant.pk),
    )


def _a_category():
    category = ProductCategoryFactory()
    return type(category), category.pk, type(category).lock_ordering


def _a_value_and_its_attribute():
    value = AttributeValueFactory(attribute=AttributeFactory())
    attribute = value.attribute
    return type(value), value.pk, lambda: _hold(type(attribute), attribute.pk)


def _a_value_and_the_order_of_the_attributes():
    value = AttributeValueFactory(attribute=AttributeFactory())
    return type(value), value.pk, type(value.attribute).lock_ordering


@pytest.mark.parametrize(
    "build",
    [
        _a_post_and_its_series,
        _a_redirect,
        _a_membership_and_its_store,
        _a_category,
        _a_value_and_its_attribute,
        _a_value_and_the_order_of_the_attributes,
    ],
)
def test_the_page_waits_for_the_first_lock_without_its_row(
    build: Callable[[], tuple],
):
    model, pk, first_lock = build()
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    meta = model._meta
    url = reverse(f"admin:{meta.app_label}_{meta.model_name}_change", args=[pk])
    posts = browser_posts(client.get(url))
    schema = connection.schema_name
    failures: list[BaseException] = []

    def save() -> None:
        with schema_context(schema):
            client.post(url, posts)

    with transaction.atomic():
        first_lock()
        saving = in_thread(save, failures)
        assert saving.blocked_within(WAIT)
        # Raises at once when the page holds it.
        model._base_manager.select_for_update(nowait=True).get(pk=pk)
    saving.finish(WAIT)

    assert failures == []


def _through_the_api(post: BlogPost) -> None:
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))
    response = client.patch(
        reverse("blog-post-detail", args=[post.pk]),
        {"featured": True},
        format="json",
    )
    assert response.status_code == 200, response.content


def _through_a_like(post: BlogPost) -> None:
    client = APIClient()
    client.force_authenticate(UserAccountFactory())
    response = client.put(reverse("blog-post-like", args=[post.pk]))
    assert response.status_code == 200, response.content


def _through_an_ai_app(post: BlogPost) -> None:
    update_draft_post(None, {"post": post, "level": BlogPostLevel.EASY})


@pytest.mark.parametrize(
    "save", [_through_the_api, _through_a_like, _through_an_ai_app]
)
def test_every_save_of_a_post_waits_for_its_series_without_the_post(save):
    """As the page does: each writes the post, which places it in its
    series."""
    published = save is not _through_an_ai_app
    series = BlogSeriesFactory()
    post = BlogPostFactory(series=series, is_published=published)
    schema = connection.schema_name
    failures: list[BaseException] = []

    def run() -> None:
        with schema_context(schema):
            save(post)

    with transaction.atomic():
        _hold(BlogSeries, series.pk)
        saving = in_thread(run, failures)
        assert saving.blocked_within(WAIT), failures
        BlogPost.objects.select_for_update(nowait=True).get(pk=post.pk)
    saving.finish(WAIT)

    assert failures == []


def test_the_series_a_post_was_moved_to_meanwhile_is_locked_too():
    """Which series the post is in is read before it can be locked, and the
    post is moved while the lock is waited for."""
    # The one it goes to has the lower key: locked after the other, it would be
    # taken against the order of every other writer.
    to, left = BlogSeriesFactory(), BlogSeriesFactory()
    post = BlogPostFactory(series=left)
    schema = connection.schema_name
    failures: list[BaseException] = []
    held: list[int] = []

    def lock() -> None:
        with schema_context(schema), transaction.atomic():
            BlogPost.lock_series_of(post.pk)
            locked.set()
            assert done.wait(WAIT), "the test did not look"

    locked, done = threading.Event(), threading.Event()
    with transaction.atomic():
        _hold(BlogSeries, left.pk)
        BlogPost.objects.filter(pk=post.pk).update(series=to)
        locking = in_thread(lock, failures)
        assert locking.blocked_within(WAIT), failures
    try:
        assert locked.wait(WAIT), "it never had its locks"
        for series in (to, left):
            with transaction.atomic():
                if not BlogSeries.objects.select_for_update(
                    skip_locked=True
                ).filter(pk=series.pk):
                    held.append(series.pk)
    finally:
        done.set()
        locking.finish(WAIT)

    assert failures == []
    assert held == [to.pk]


def _staff_api() -> APIClient:
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))
    return client


def _an_api_save(rows) -> None:
    response = _staff_api().patch(
        reverse("blog-category-detail", args=[rows[1].pk]),
        {"slug": "moved"},
        format="json",
    )
    assert response.status_code == 200, response.content


def _the_api_reorder(rows) -> None:
    response = _staff_api().post(
        reverse("blog-category-reorder"),
        {
            "categories": [
                {"id": row.pk, "sortOrder": place}
                for place, row in enumerate(reversed(rows))
            ]
        },
        format="json",
    )
    assert response.status_code == 200, response.content


def _a_drag_in_the_list(rows) -> None:
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True), backend=PLATFORM_STAFF_BACKEND_PATH
    )
    posts = {
        "form-TOTAL_FORMS": len(rows),
        "form-INITIAL_FORMS": len(rows),
        "_save": "Save",
    }
    for i, row in enumerate(rows):
        posts[f"form-{i}-id"] = row.pk
        posts[f"initial-form-{i}-sort_order"] = row.sort_order
        posts[f"form-{i}-sort_order"] = len(rows) - 1 - i
    response = client.post(reverse("admin:blog_blogcategory_changelist"), posts)
    assert response.status_code == 302, response.content


def _a_move(rows) -> None:
    rows[1].move_up()


def _a_bulk_action(rows) -> None:
    model = type(rows[0])
    update_each(model.objects.filter(pk__in=[r.pk for r in rows]), slug="")


@pytest.mark.parametrize(
    "write",
    [
        _an_api_save,
        _the_api_reorder,
        _a_drag_in_the_list,
        _a_move,
        _a_bulk_action,
    ],
)
def test_who_writes_sortable_rows_waits_for_the_ordering_without_any(write):
    """As a deletion does, which writes the rows after the one that goes."""
    rows = [BlogCategoryFactory() for _ in range(3)]
    model = type(rows[0])
    assert issubclass(model, SortableModel)
    schema = connection.schema_name
    failures: list[BaseException] = []

    def run() -> None:
        with schema_context(schema):
            write(rows)

    with transaction.atomic():
        model.lock_ordering()
        writing = in_thread(run, failures)
        assert writing.blocked_within(WAIT), failures
        list(model._base_manager.select_for_update(nowait=True))
    writing.finish(WAIT)

    assert failures == []


def test_a_parent_waits_for_its_row_before_it_deletes_any_of_its_rows():
    """The deletion of one of them holds the parent first, too."""
    value = AttributeValueFactory(attribute=AttributeFactory())
    failures: list[BaseException] = []

    with transaction.atomic():
        _hold(type(value.attribute), value.attribute_id)
        deleting = in_thread(
            type(value.attribute).objects.get(pk=value.attribute_id).delete,
            failures,
        )
        assert deleting.blocked_within(WAIT), failures
        type(value)._base_manager.select_for_update(nowait=True).get(
            pk=value.pk
        )
    deleting.finish(WAIT)

    assert failures == []
    assert not type(value).objects.filter(pk=value.pk).exists()
