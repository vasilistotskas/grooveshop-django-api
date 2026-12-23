"""``videos`` on a post's detail answer: what the storefront tells a search
engine about the YouTube videos of the body it shows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from blog.factories.author import BlogAuthorFactory
from blog.factories.category import BlogCategoryFactory
from blog.models import BlogPost
from core.cache.invalidation import (
    _pending_codes,
    connect_surface_invalidation,
    disconnect_surface_invalidation,
)
from tests.utils.youtube import OTHER_VIDEO, VIDEO, embed, item, listed
from videos import youtube
from videos.models import YouTubeVideo

pytestmark = pytest.mark.django_db

THIRD_VIDEO = "abcdefghijk"


def _known(video_id: str, **values) -> YouTubeVideo:
    return YouTubeVideo.objects.create(
        **{
            "video_id": video_id,
            "name": f"Video {video_id}",
            "description": "",
            "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "published_at": datetime(2024, 3, 5, 14, 0, 12, tzinfo=UTC),
            "duration": "PT4M13S",
            "fetched_at": timezone.now(),
            **values,
        }
    )


def _post(slug: str = "post", **bodies: str) -> BlogPost:
    post = BlogPost(
        slug=slug,
        author=BlogAuthorFactory(),
        category=BlogCategoryFactory(),
        is_published=True,
    )
    for language, body in bodies.items():
        post.set_current_language(language)
        post.title = "Title" if body else ""
        post.body = body
    post.save()
    return post


def _videos(post: BlogPost, language: str = "el") -> list[dict]:
    response = APIClient().get(
        reverse("blog-post-detail", args=[post.pk]),
        headers={"X-Language": language},
    )
    assert response.status_code == 200
    return response.json()["videos"]


def _video_ids(post: BlogPost, language: str = "el") -> list[str]:
    return [video["videoId"] for video in _videos(post, language)]


def test_each_video_carries_what_a_search_engine_asks_for():
    _known(VIDEO, name="A title", description="About it")

    (video,) = _videos(_post(el=embed(VIDEO)))

    uploaded = datetime.fromisoformat(video.pop("uploadDate"))
    assert uploaded == datetime(2024, 3, 5, 14, 0, 12, tzinfo=UTC)
    assert uploaded.utcoffset() is not None
    assert video == {
        "videoId": VIDEO,
        "name": "A title",
        "description": "About it",
        "thumbnailUrl": f"https://i.ytimg.com/vi/{VIDEO}/hqdefault.jpg",
        "duration": "PT4M13S",
        "embedUrl": f"https://www.youtube-nocookie.com/embed/{VIDEO}",
    }


def test_they_stand_in_the_order_of_the_body_and_an_unknown_one_is_left_out():
    _known(VIDEO)
    _known(OTHER_VIDEO)

    post = _post(
        el=embed(OTHER_VIDEO)
        + embed(THIRD_VIDEO)
        + embed(VIDEO)
        + embed(OTHER_VIDEO)
    )

    assert _video_ids(post) == [OTHER_VIDEO, VIDEO]


def test_the_language_asked_for_decides():
    _known(VIDEO)
    _known(OTHER_VIDEO)
    post = _post(el=embed(VIDEO), en=embed(OTHER_VIDEO))

    assert _video_ids(post, "el") == [VIDEO]
    assert _video_ids(post, "en") == [OTHER_VIDEO]


@pytest.mark.parametrize("bodies", [{}, {"en": ""}], ids=["none", "empty"])
def test_a_language_the_post_is_not_written_in_shows_the_stores(bodies):
    _known(VIDEO)

    assert _video_ids(_post(el=embed(VIDEO), **bodies), "en") == [VIDEO]


def test_a_text_without_a_video_does_not_borrow_another_languages():
    _known(VIDEO)

    assert _video_ids(_post(el=embed(VIDEO), en="<p>text</p>"), "en") == []


def test_nothing_known_is_an_empty_list():
    assert _videos(_post(el=embed(VIDEO))) == []
    assert _videos(_post(slug="plain", el="<p>text</p>")) == []


def test_details_past_their_time_are_not_shown_even_before_the_purge():
    _known(VIDEO, fetched_at=timezone.now() - timedelta(days=29))
    _known(OTHER_VIDEO, fetched_at=timezone.now() - timedelta(days=27))

    post = _post(el=embed(VIDEO) + embed(OTHER_VIDEO))

    assert _video_ids(post) == [OTHER_VIDEO]


def test_only_the_detail_asks_and_once():
    _known(VIDEO)
    _known(OTHER_VIDEO)
    post = _post(el=embed(VIDEO) + embed(OTHER_VIDEO))
    table = YouTubeVideo._meta.db_table

    with CaptureQueriesContext(
        connection,
    ) as detail:
        _videos(post)
    with CaptureQueriesContext(connection) as listing:
        response = APIClient().get(reverse("blog-post-list"))

    assert sum(table in query["sql"] for query in detail) == 1
    assert sum(table in query["sql"] for query in listing) == 0
    assert "videos" not in response.json()["results"][0]


class TestTheArticlesCache:
    """The details arrive after the post's save purged its pages, so their own
    arrival, change and end purge the blog surface again."""

    @pytest.fixture(autouse=True)
    def _purges(self, settings):
        _post(el=embed(VIDEO))
        settings.YOUTUBE_DATA_API_KEY = "key"
        self.stale = _pending_codes(connection.schema_name)
        connect_surface_invalidation(force=True)
        # The set is what a commit hands to the purge: keep it to be read.
        with mock.patch("core.cache.invalidation._flush"):
            self.stale.clear()
            yield
        disconnect_surface_invalidation()
        self.stale.clear()

    def _refresh(self, *items) -> set[str]:
        self.stale.clear()
        with mock.patch(
            "videos.youtube.requests.get", return_value=listed(*items)
        ):
            youtube.refresh_all()
        return set(self.stale)

    def test_arriving_changing_and_going_each_purge_the_blog(self):
        assert self._refresh(item(VIDEO)) == {"blog"}
        assert self._refresh(item(VIDEO, snippet__title="New")) == {"blog"}
        assert self._refresh() == {"blog"}

    def test_a_refresh_that_finds_nothing_new_purges_nothing(self):
        self._refresh(item(VIDEO))

        assert self._refresh(item(VIDEO)) == set()

    def test_running_out_of_time_purges_the_blog(self):
        self._refresh(item(VIDEO))
        YouTubeVideo.objects.update(fetched_at=datetime(2024, 1, 1, tzinfo=UTC))
        self.stale.clear()

        assert youtube.purge_expired() == 1
        assert self.stale == {"blog"}
