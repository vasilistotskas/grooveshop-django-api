"""The series page orders a series by dragging, and the post page puts a
post in one."""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from blog.enum import BlogPostLevel
from blog.factories.post import BlogPostFactory
from blog.factories.series import BlogSeriesFactory
from blog.models.post import BlogPost
from tenant.auth_backends import PLATFORM_STAFF_BACKEND_PATH
from tests.utils.admin_forms import submit_change_page
from user.factories.account import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


@pytest.fixture
def client():
    client = Client()
    client.force_login(
        UserAccountFactory(is_staff=True, is_superuser=True, num_addresses=0),
        backend=PLATFORM_STAFF_BACKEND_PATH,
    )
    return client


def _places(series) -> list[tuple[int, int]]:
    return list(
        BlogPost.objects.filter(series=series)
        .order_by("series_position")
        .values_list("pk", "series_position")
    )


def test_dragging_two_parts_swaps_their_places(client):
    series = BlogSeriesFactory()
    first = BlogPostFactory.create(series=series, series_position=0)
    second = BlogPostFactory.create(series=series, series_position=1)
    url = reverse("admin:blog_blogseries_change", args=[series.pk])
    page = client.get(url)
    formset = page.context["inline_admin_formsets"][0].formset
    assert [form.instance.pk for form in formset.forms] == [
        first.pk,
        second.pk,
    ]

    # What Unfold's drag writes: each row's new index.
    response = submit_change_page(
        client,
        url,
        **{
            formset.forms[0].add_prefix("series_position"): 1,
            formset.forms[1].add_prefix("series_position"): 0,
        },
    )

    assert response.status_code == 302, response.context_data["errors"]
    assert _places(series) == [(second.pk, 0), (first.pk, 1)]


def test_the_series_page_lists_the_parts_and_adds_none(client):
    series = BlogSeriesFactory()
    BlogPostFactory.create(series=series)

    page = client.get(reverse("admin:blog_blogseries_change", args=[series.pk]))

    inline = page.context["inline_admin_formsets"][0]
    assert inline.has_add_permission is False
    assert inline.formset.can_delete is False
    assert len(inline.formset.forms) == 1


def _change_post(client, post, **changes):
    url = reverse("admin:blog_blogpost_change", args=[post.pk])
    return submit_change_page(client, url, **changes)


def test_a_post_joins_a_series_at_the_end_when_no_order_is_given(client):
    series = BlogSeriesFactory()
    BlogPostFactory.create(series=series, series_position=4)
    post = BlogPostFactory.create(is_published=True)

    response = _change_post(client, post, series=series.pk)

    assert response.status_code == 302, response.context_data["errors"]
    post.refresh_from_db()
    assert (post.series_id, post.series_position) == (series.pk, 5)


def test_an_order_another_part_holds_is_refused(client):
    series = BlogSeriesFactory()
    BlogPostFactory.create(series=series, series_position=1)
    post = BlogPostFactory.create(is_published=True)

    response = _change_post(client, post, series=series.pk, series_position=1)

    assert response.status_code == 200
    assert response.context["adminform"].form.non_field_errors() == [
        "Blog Post with this Series and Order in the series already exists."
    ]
    post.refresh_from_db()
    assert post.series_id is None


@pytest.mark.parametrize(
    ("action", "level"),
    [
        ("set_level_easy", BlogPostLevel.EASY),
        ("set_level_medium", BlogPostLevel.MEDIUM),
        ("set_level_advanced", BlogPostLevel.ADVANCED),
        ("clear_level", None),
    ],
)
def test_the_level_bulk_actions(client, action, level):
    before = BlogPostLevel.EASY if level is None else None
    picked = BlogPostFactory.create(level=before)
    other = BlogPostFactory.create(level=before)

    response = client.post(
        reverse("admin:blog_blogpost_changelist"),
        {"action": action, "_selected_action": [picked.pk]},
    )

    assert response.status_code == 302
    picked.refresh_from_db()
    other.refresh_from_db()
    assert (picked.level, other.level) == (level, before)
