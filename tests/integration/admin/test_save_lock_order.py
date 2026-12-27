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

from agent.actions.blog import update_draft_post
from blog.enum import BlogPostLevel
from blog.factories.post import BlogPostFactory
from blog.factories.series import BlogSeriesFactory
from blog.models.post import BlogPost
from blog.models.series import BlogSeries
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


@pytest.mark.parametrize(
    "build", [_a_post_and_its_series, _a_redirect, _a_membership_and_its_store]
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
