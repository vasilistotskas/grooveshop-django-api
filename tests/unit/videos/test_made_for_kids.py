"""Whether each embedded video is Made For Kids: what is stored of YouTube's
answer, and what a change of it purges."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from blog.models import BlogPost
from core.cache.invalidation import (
    _pending_codes,
    connect_surface_invalidation,
    disconnect_surface_invalidation,
)
from product.factories.product import ProductFactory
from tests.utils.concurrency import in_thread
from tests.utils.youtube import OTHER_VIDEO, VIDEO, embed, item, listed
from videos import youtube
from videos.models import EmbeddedVideo, YouTubeVideo
from videos.tasks import fetch_new_youtube_videos, purge_expired_youtube_videos

pytestmark = pytest.mark.django_db


@pytest.fixture
def answers(settings):
    """Save a post that embeds VIDEO unanswered, then answer as told."""
    _post(embed(VIDEO))
    settings.YOUTUBE_DATA_API_KEY = "key"

    def refresh(*items) -> None:
        with patch("videos.youtube.requests.get", return_value=listed(*items)):
            youtube.refresh_all()

    return refresh


def _post(body: str, slug: str = "post") -> BlogPost:
    post = BlogPost(slug=slug)
    post.set_current_language("el")
    post.title = "Title"
    post.body = body
    post.save()
    return post


def _status(video_id: str = VIDEO) -> bool | None:
    return EmbeddedVideo.objects.get(pk=video_id).made_for_kids


@pytest.mark.parametrize("status", [True, False])
def test_what_youtube_says_is_kept(answers, status):
    answers(item(VIDEO, status__madeForKids=status))

    assert _status() is status
    assert youtube.made_for_kids() == {VIDEO: status}


@pytest.mark.parametrize("said", [None, "false", 0])
def test_an_answer_without_it_is_not_known_and_never_no(answers, said):
    answers(item(VIDEO))
    answers(item(VIDEO, status__madeForKids=said))

    assert _status() is None
    assert youtube.made_for_kids() == {}


def test_a_video_youtube_no_longer_answers_about_is_not_known(answers):
    answers(item(VIDEO))
    answers()

    assert _status() is None


def test_a_live_broadcast_has_a_status_and_no_details(answers):
    """It plays in the page, though there is nothing to describe yet."""
    answers(item(VIDEO, contentDetails__duration="P0D"))

    assert _status() is False
    assert not YouTubeVideo.objects.exists()


def test_a_video_no_text_embeds_any_more_goes(answers):
    answers(item(VIDEO))
    BlogPost.objects.all().delete()
    answers()

    assert not EmbeddedVideo.objects.exists()


def test_a_status_out_of_time_is_not_used_before_the_purge_either():
    looked_up = timezone.now() - timedelta(days=29)
    EmbeddedVideo.objects.create(
        video_id=VIDEO,
        made_for_kids=False,
        checked_at=looked_up,
        seen_at=looked_up,
    )

    assert youtube.made_for_kids() == {}


def test_a_video_whose_details_alone_are_unknown_is_looked_up_again(answers):
    """A broadcast that ended since: a save brings its details."""
    answers(item(VIDEO, contentDetails__duration="P0D"))

    with patch("videos.youtube.requests.get", return_value=listed(item(VIDEO))):
        fetch_new_youtube_videos([VIDEO])

    assert YouTubeVideo.objects.filter(pk=VIDEO).exists()


class TestPurges:
    @pytest.fixture(autouse=True)
    def _purges(self, answers, settings):
        # The marks no signal makes are skipped while nothing is cached.
        settings.DISABLE_CACHE = False
        self.refresh = answers
        self.stale = _pending_codes("public")
        connect_surface_invalidation(force=True)
        with patch("core.cache.invalidation._flush"):
            self.stale.clear()
            yield
        disconnect_surface_invalidation()
        self.stale.clear()

    def _stale_after(self, *items) -> set[str]:
        self.stale.clear()
        self.refresh(*items)
        return set(self.stale)

    def test_a_status_purges_what_a_save_of_the_text_would(self):
        product = ProductFactory()
        product.set_current_language("el")
        product.description = embed(OTHER_VIDEO)
        with patch("videos.signals.fetch_new_youtube_videos"):
            product.save()
        videos = item(VIDEO), item(OTHER_VIDEO)
        self.refresh(*videos)
        assert self._stale_after(*videos) == set()

        kids = item(OTHER_VIDEO, status__madeForKids=True)

        assert self._stale_after(item(VIDEO), kids) == {
            "products",
            "sitemap_seo",
        }

    def test_running_out_of_time_purges_them(self):
        self.refresh(item(VIDEO))
        long_ago = timezone.now() - timedelta(days=29)
        EmbeddedVideo.objects.update(checked_at=long_ago)
        self.stale.clear()

        assert purge_expired_youtube_videos() == {"deleted": 0}

        assert self.stale == {"blog", "sitemap_seo"}

    def test_details_that_show_again_unchanged_purge_the_blog(self):
        """Hidden for being out of time, and never purged: what the blog's
        cache says of the video is that there is none."""
        self.refresh(item(VIDEO))
        long_ago = timezone.now() - timedelta(days=29)
        YouTubeVideo.objects.update(fetched_at=long_ago)

        assert self._stale_after(item(VIDEO)) == {"blog"}

    def test_the_first_and_the_last_video_purge_the_privacy_policy(self):
        self.refresh(item(VIDEO))
        BlogPost.objects.all().delete()

        assert "page_config" in self._stale_after()

        self.stale.clear()
        with patch(
            "videos.youtube.requests.get", return_value=listed(item(VIDEO))
        ):
            _post(embed(VIDEO), slug="again")
        assert "page_config" in self.stale


@pytest.mark.django_db(transaction=True)
def test_the_purge_cannot_take_a_row_that_is_being_kept(settings):
    """The purge finds the row out of time; the refresh, which read it first,
    renews it. The purge waits, reads it again, and leaves it."""
    settings.YOUTUBE_DATA_API_KEY = "key"
    long_ago = timezone.now() - timedelta(days=29)
    with patch("videos.youtube.requests.get", return_value=listed(item(VIDEO))):
        _post(embed(VIDEO))
    YouTubeVideo.objects.update(fetched_at=long_ago)
    EmbeddedVideo.objects.update(checked_at=long_ago)
    failures: list[BaseException] = []
    purges = []
    oldest_allowed = youtube._oldest_allowed

    def purge_meanwhile():
        # First called between the read of the details and their writes.
        if not purges:
            purges.append(None)
            purge = in_thread(purge_expired_youtube_videos, failures)
            purges[0] = purge, purge.blocked_within(20)
        return oldest_allowed()

    with (
        patch("videos.youtube._oldest_allowed", side_effect=purge_meanwhile),
        patch("videos.youtube.requests.get", return_value=listed(item(VIDEO))),
    ):
        youtube.refresh_all()

    ((purge, waited),) = purges
    purge.finish(30)
    assert (failures, waited) == ([], True)
    assert YouTubeVideo.objects.get().fetched_at > long_ago
    assert _status() is False
