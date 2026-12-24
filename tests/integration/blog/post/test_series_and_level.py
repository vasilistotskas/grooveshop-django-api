"""A series of posts (django#1088) and a post's level (django#1089)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from blog.enum import BlogPostLevel
from blog.factories.post import BlogPostFactory
from blog.models.post import BlogPost
from blog.models.series import BlogSeries
from blog.serializers.series import BlogPostSeriesSerializer
from blog.series_place import series_place
from tests.utils.concurrency import in_thread
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db


def _series(name: str = "Οδηγός") -> BlogSeries:
    series = BlogSeries()
    series.set_current_language("el")
    series.name = name
    series.save()
    return series


def _post(title: str, **fields) -> BlogPost:
    post = BlogPostFactory.create(
        is_published=fields.pop("is_published", True), **fields
    )
    post.set_current_language("el")
    post.title = title
    post.save()
    return post


def _detail(post: BlogPost, client: APIClient | None = None) -> dict:
    response = (client or APIClient()).get(
        reverse("blog-post-detail", kwargs={"pk": post.pk})
    )
    assert response.status_code == 200, response.content
    return response.json()


def _link(post: BlogPost) -> dict:
    return {
        "id": post.pk,
        "slug": post.slug,
        "translations": {
            code: {
                "title": post.safe_translation_getter(
                    "title", language_code=code
                )
            }
            for code in post.get_available_languages()
        },
    }


def _places(series: BlogSeries) -> list[tuple[int, int | None]]:
    return list(
        BlogPost.objects.filter(series=series)
        .order_by("series_position")
        .values_list("pk", "series_position")
    )


def test_a_post_outside_a_series_has_neither_series_nor_level():
    body = _detail(_post("Μόνο"))

    assert body["series"] is None
    assert body["level"] is None


def test_the_reader_sees_only_the_parts_they_may_read():
    series = _series()
    first = _post("Πρώτο", series=series)
    _post("Πρόχειρο", series=series, is_published=False)
    _post(
        "Προγραμματισμένο",
        series=series,
        published_at=timezone.now() + timedelta(days=1),
    )
    last = _post("Τέταρτο", series=series)

    body = _detail(first)["series"]

    assert body == {
        "id": series.pk,
        "translations": {"el": {"name": "Οδηγός"}},
        "position": 1,
        "total": 2,
        "previous": None,
        "next": _link(last),
    }
    end = _detail(last)["series"]
    assert (end["position"], end["total"], end["next"]) == (2, 2, None)
    assert end["previous"] == _link(first)


def test_store_staff_count_the_drafts_they_preview():
    series = _series()
    _post("Πρώτο", series=series)
    draft = _post("Πρόχειρο", series=series, is_published=False)
    client = APIClient()
    client.force_authenticate(UserAccountFactory(admin=True))

    body = _detail(draft, client)["series"]

    assert (body["position"], body["total"]) == (2, 2)


def test_a_scheduled_part_shows_once_its_date_has_passed():
    series = _series()
    first = _post("Πρώτο", series=series)
    later = _post(
        "Δεύτερο",
        series=series,
        published_at=timezone.now() + timedelta(days=1),
    )
    assert _detail(first)["series"]["total"] == 1

    BlogPost.objects.filter(pk=later.pk).update(
        published_at=timezone.now() - timedelta(seconds=1)
    )

    assert _detail(first)["series"]["next"] == _link(later)


def test_moving_a_part_changes_what_comes_next():
    series = _series()
    first = _post("Πρώτο", series=series)
    second = _post("Δεύτερο", series=series)
    third = _post("Τρίτο", series=series)

    second.series_position = 10
    second.save()

    assert _detail(first)["series"]["next"] == _link(third)
    assert _detail(second)["series"]["previous"] == _link(third)


def test_the_level_is_in_the_list_and_the_detail():
    post = _post("Δύσκολο", level=BlogPostLevel.ADVANCED)

    listed = APIClient().get(reverse("blog-post-list")).json()["results"]

    assert [(row["id"], row["level"]) for row in listed] == [(post.pk, 3)]
    assert "series" not in listed[0]
    assert _detail(post)["level"] == 3


def test_a_post_added_without_a_place_goes_last():
    series = _series()

    first = _post("Πρώτο", series=series)
    moved = _post("Τελευταίο", series=series, series_position=7)
    added = _post("Νέο", series=series)

    assert _places(series) == [(first.pk, 1), (moved.pk, 7), (added.pk, 8)]


def test_leaving_the_series_clears_the_place():
    series = _series()
    post = _post("Πρώτο", series=series)

    post.series = None
    post.save()

    post.refresh_from_db()
    assert (post.series_id, post.series_position) == (None, None)


def test_deleting_a_series_takes_its_posts_out_of_it():
    series = _series()
    post = _post("Πρώτο", series=series)

    series.delete()

    post.refresh_from_db()
    assert (post.series_id, post.series_position) == (None, None)


def test_two_parts_cannot_share_a_place():
    series = _series()
    _post("Πρώτο", series=series, series_position=1)
    _post("Δεύτερο", series=series, series_position=1)

    # Deferred: the database checks at commit.
    with pytest.raises(IntegrityError, match="blog_post_series_position_uniq"):
        connection.check_constraints()


def test_a_place_without_a_series_is_refused_by_the_database():
    post = _post("Μόνο")

    with pytest.raises(IntegrityError, match="blog_post_series_has_position"):
        BlogPost.objects.filter(pk=post.pk).update(series_position=1)


def test_a_post_moved_in_code_goes_last_in_its_new_series():
    one, two = _series(), _series("Άλλη")
    _post("Εκεί", series=two, series_position=1)
    post = _post("Μετακινείται", series=one, series_position=1)

    post.series = two
    post.save()

    assert (post.series_id, post.series_position) == (two.pk, 2)


def test_a_save_keeps_an_order_changed_since_the_post_was_read():
    series = _series()
    post = BlogPost.objects.get(
        pk=_post("Πρώτο", series=series, series_position=1).pk
    )
    BlogPost.objects.filter(pk=post.pk).update(series_position=7)

    post.save()

    assert _places(series) == [(post.pk, 7)]


def test_a_post_unpublished_since_it_was_read_has_no_place():
    series = _series()
    post = _post("Πρώτο", series=series)
    BlogPost.objects.filter(pk=post.pk).update(is_published=False)

    assert series_place(post, AnonymousUser()) is None


def test_the_links_to_other_parts_read_no_bodies():
    series = _series()
    _post("Πρώτο", series=series)
    second = _post("Δεύτερο", series=series)
    second = BlogPost.objects.get(pk=second.pk)

    with CaptureQueriesContext(connection) as queries:
        place = series_place(second, AnonymousUser())
        served = BlogPostSeriesSerializer(place).data

    assert served["previous"]["translations"]["el"] == {"title": "Πρώτο"}
    assert not [q["sql"] for q in queries if '"body"' in q["sql"]]


@pytest.mark.django_db(transaction=True)
def test_the_second_of_two_posts_given_one_order_is_refused():
    series = _series()
    one, two = _post("Ένα"), _post("Δύο")
    failures: list[BaseException] = []

    def place_two() -> None:
        post = BlogPost.objects.get(pk=two.pk)
        post.series, post.series_position = series, 3
        with transaction.atomic():
            post.full_clean()
            post.save()

    with transaction.atomic():
        one.series, one.series_position = series, 3
        one.full_clean()
        one.save()
        second = in_thread(place_two, failures)
        assert second.blocked_within(10)
    second.finish(30)

    [failure] = failures
    assert isinstance(failure, ValidationError)
    assert _places(series) == [(one.pk, 3)]


@pytest.mark.django_db(transaction=True)
def test_two_posts_added_at_once_take_two_places():
    series = _series()
    one, two = _post("Ένα"), _post("Δύο")
    failures: list[BaseException] = []

    def add_two() -> None:
        post = BlogPost.objects.get(pk=two.pk)
        post.series = series
        post.save()

    with transaction.atomic():
        one.series = series
        one.save()
        second = in_thread(add_two, failures)
        assert second.blocked_within(10)
    second.finish(30)

    assert failures == []
    assert _places(series) == [(one.pk, 1), (two.pk, 2)]
