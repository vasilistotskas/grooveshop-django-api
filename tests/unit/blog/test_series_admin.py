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
from tests.utils.admin_forms import form_data, submit_change_page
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


def test_a_part_moved_to_another_series_goes_last_there(client):
    one, two = BlogSeriesFactory(), BlogSeriesFactory()
    BlogPostFactory.create(series=two, series_position=1)
    post = BlogPostFactory.create(
        is_published=True, series=one, series_position=1
    )

    response = _change_post(client, post, series=two.pk)

    assert response.status_code == 302, response.context_data["errors"]
    post.refresh_from_db()
    assert (post.series_id, post.series_position) == (two.pk, 2)


def _page_data(client, url) -> dict:
    """What the page at *url* posts if saved as it is now."""
    page = client.get(url)
    data = form_data(page.context["adminform"].form)
    for inline in page.context["inline_admin_formsets"]:
        data.update(form_data(inline.formset.management_form))
        for form in inline.formset.forms:
            data.update(form_data(form))
    return data


def test_a_save_of_the_post_keeps_an_order_dragged_since_it_was_opened(client):
    series = BlogSeriesFactory()
    post = BlogPostFactory.create(
        is_published=True, series=series, series_position=1
    )
    url = reverse("admin:blog_blogpost_change", args=[post.pk])
    opened = _page_data(client, url)
    BlogPost.objects.filter(pk=post.pk).update(series_position=7)

    response = client.post(url, opened)

    assert response.status_code == 302, response.context_data["errors"]
    post.refresh_from_db()
    assert post.series_position == 7


def _added_first(series, first, second) -> None:
    added = BlogPostFactory.create(series=series, series_position=5)
    BlogPost.objects.filter(pk=added.pk).update(series_position=0)
    BlogPost.objects.filter(pk=first.pk).update(series_position=1)
    BlogPost.objects.filter(pk=second.pk).update(series_position=2)


def _swapped(series, first, second) -> None:
    BlogPost.objects.filter(pk=first.pk).update(series_position=9)
    BlogPost.objects.filter(pk=second.pk).update(series_position=0)
    BlogPost.objects.filter(pk=first.pk).update(series_position=1)


def _taken_out(series, first, second) -> None:
    BlogPost.objects.filter(pk=second.pk).update(
        series=None, series_position=None
    )


@pytest.mark.parametrize("meanwhile", [_added_first, _swapped, _taken_out])
def test_a_series_page_opened_before_another_change_saves_nothing(
    client, meanwhile
):
    series = BlogSeriesFactory()
    first = BlogPostFactory.create(series=series, series_position=0)
    second = BlogPostFactory.create(series=series, series_position=1)
    url = reverse("admin:blog_blogseries_change", args=[series.pk])
    opened = _page_data(client, url)
    meanwhile(series, first, second)
    changed = _places(series)

    response = client.post(url, opened)

    assert response.status_code == 200
    formset = response.context["inline_admin_formsets"][0].formset
    assert formset.non_form_errors() == [
        (
            "The parts of this series or their order changed after you "
            "opened the page. Reload it and try again."
        )
    ]
    assert _places(series) == changed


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
