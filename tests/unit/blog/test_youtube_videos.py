"""What a store keeps about the YouTube videos its posts embed
(``blog.youtube``), from a saved post to the daily refresh and purge."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import requests
from celery.exceptions import Retry
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from blog.models import BlogPost, YouTubeVideo
from blog.tasks import (
    fetch_new_youtube_videos,
    purge_expired_youtube_videos,
    refresh_youtube_videos,
)
from core.retry import is_permanent_failure
from tests.utils.youtube import (
    OTHER_VIDEO,
    VIDEO,
    answer,
    embed,
    item,
    listed,
    refused,
    thumbnail,
)

pytestmark = pytest.mark.django_db

KEY = "the-secret-key"


@pytest.fixture(autouse=True)
def _with_a_key(settings):
    settings.YOUTUBE_DATA_API_KEY = KEY


@pytest.fixture
def youtube():
    """YouTube, answering for every id it is asked about unless told
    otherwise."""

    def every_video(url, *, params, **kwargs):
        return listed(*(item(i) for i in params["id"].split(",")))

    with patch("blog.youtube.requests.get", side_effect=every_video) as get:
        yield get


def _post(slug: str = "post", **bodies: str) -> BlogPost:
    post = BlogPost(slug=slug)
    for language, body in bodies.items():
        post.set_current_language(language)
        post.title = "Title"
        post.body = body
    post.save()
    return post


def _known(video_id: str, **values) -> YouTubeVideo:
    return YouTubeVideo.objects.create(
        **{
            "video_id": video_id,
            "name": f"Video {video_id}",
            "description": f"About {video_id}\n\nMore & more",
            "thumbnail_url": (
                f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
            ),
            "published_at": datetime(2024, 3, 5, 14, 0, 12, tzinfo=UTC),
            "duration": "PT4M13S",
            "fetched_at": timezone.now(),
            **values,
        }
    )


def _ids() -> set[str]:
    return set(YouTubeVideo.objects.values_list("video_id", flat=True))


def _asked(youtube) -> list[list[str]]:
    return [
        call.kwargs["params"]["id"].split(",")
        for call in youtube.call_args_list
    ]


class TestSavedPost:
    def test_its_videos_are_fetched_in_every_language(self, youtube):
        _post(el=embed(VIDEO), en=embed(OTHER_VIDEO))

        assert _ids() == {VIDEO, OTHER_VIDEO}
        video = YouTubeVideo.objects.get(pk=VIDEO)
        assert video.name == f"Video {VIDEO}"
        assert video.description == f"About {VIDEO}\n\nMore & more"
        assert video.published_at == datetime(2024, 3, 5, 14, 0, 12, tzinfo=UTC)
        assert video.duration == "PT4M13S"
        assert video.thumbnail_url == (
            f"https://i.ytimg.com/vi/{VIDEO}/maxresdefault.jpg"
        )
        assert video.embed_url == (
            f"https://www.youtube-nocookie.com/embed/{VIDEO}"
        )

    def test_a_known_video_is_not_asked_for_again(self, youtube):
        _known(VIDEO)

        _post(el=embed(VIDEO) + embed(OTHER_VIDEO))

        assert _asked(youtube) == [[OTHER_VIDEO]]

    def test_a_body_without_a_video_queues_nothing(self):
        with patch("blog.signals.fetch_new_youtube_videos") as task:
            _post(el="<p>text</p>")
            _post(slug="bodyless", el="")

        task.apply_async.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_youtube_is_asked_only_once_the_save_commits(self, youtube):
        with transaction.atomic():
            _post(el=embed(VIDEO))
            assert youtube.call_count == 0

        assert _asked(youtube) == [[VIDEO]]


class TestRequest:
    def test_the_key_travels_in_the_header_alone(self, youtube):
        fetch_new_youtube_videos([VIDEO])

        (url,) = youtube.call_args.args
        sent = youtube.call_args.kwargs
        assert url == "https://youtube.googleapis.com/youtube/v3/videos"
        assert sent["params"] == {
            "part": "snippet,contentDetails,status",
            "id": VIDEO,
        }
        assert sent["headers"] == {"X-goog-api-key": KEY}
        assert sent["allow_redirects"] is False

    def test_fifty_ids_to_a_request(self, youtube):
        ids = [f"{n:011d}" for n in range(101)]

        fetch_new_youtube_videos(ids)

        assert _asked(youtube) == [ids[:50], ids[50:100], ids[100:]]
        assert YouTubeVideo.objects.count() == 101


class TestVideosNotDescribed:
    @pytest.mark.parametrize(
        "changes",
        [
            {"status__embeddable": False},
            {"contentDetails__duration": "P0D"},
            {"contentDetails__duration": None},
            {"snippet__thumbnails": None},
            {"snippet__thumbnails": {}},
        ],
        ids=["not embeddable", "live", "premiere", "no thumbnails", "empty"],
    )
    def test_it_gives_nothing_and_what_was_kept_goes(self, youtube, changes):
        _post(el=embed(VIDEO) + embed(OTHER_VIDEO))
        youtube.side_effect = [
            listed(item(VIDEO, **changes), item(OTHER_VIDEO))
        ]

        refresh_youtube_videos()

        assert _ids() == {OTHER_VIDEO}

    def test_a_private_or_removed_video_is_left_out_of_the_answer(
        self, youtube
    ):
        _post(el=embed(VIDEO) + embed(OTHER_VIDEO))
        youtube.side_effect = [listed(item(OTHER_VIDEO))]

        refresh_youtube_videos()

        assert _ids() == {OTHER_VIDEO}

    def test_the_largest_thumbnail_there_is(self, youtube):
        youtube.side_effect = [
            listed(
                item(
                    VIDEO,
                    snippet__thumbnails={
                        "high": thumbnail(VIDEO, "hqdefault", 480, 360),
                        "default": thumbnail(VIDEO, "default", 120, 90),
                    },
                )
            )
        ]

        fetch_new_youtube_videos([VIDEO])

        assert YouTubeVideo.objects.get().thumbnail_url == (
            f"https://i.ytimg.com/vi/{VIDEO}/hqdefault.jpg"
        )


class TestDailyRefresh:
    def test_it_fills_a_store_whose_posts_were_there_before(self, youtube):
        with patch("blog.signals.fetch_new_youtube_videos"):
            _post(el=embed(VIDEO), en=embed(OTHER_VIDEO))
        assert _ids() == set()

        refresh_youtube_videos()

        assert _ids() == {VIDEO, OTHER_VIDEO}

    def test_a_change_is_kept_and_an_unchanged_video_moves_its_date(
        self, youtube
    ):
        _post(el=embed(VIDEO) + embed(OTHER_VIDEO))
        yesterday = timezone.now() - timedelta(days=1)
        YouTubeVideo.objects.update(fetched_at=yesterday)
        youtube.side_effect = [
            listed(item(VIDEO, snippet__title="New title"), item(OTHER_VIDEO))
        ]

        refresh_youtube_videos()

        assert YouTubeVideo.objects.get(pk=VIDEO).name == "New title"
        assert not YouTubeVideo.objects.filter(
            fetched_at__lte=yesterday
        ).exists()

    def test_a_video_no_post_embeds_any_more_goes(self, youtube):
        post = _post(el=embed(VIDEO))
        kept = _post(slug="other", en=embed(OTHER_VIDEO))
        post.delete()

        refresh_youtube_videos()
        assert _ids() == {OTHER_VIDEO}

        kept.set_current_language("en")
        kept.body = "<p>text</p>"
        kept.save()
        refresh_youtube_videos()
        assert _ids() == set()


class TestPurge:
    @pytest.mark.parametrize(("age_days", "kept"), [(29, False), (27, True)])
    def test_boundary(self, age_days, kept):
        _known(VIDEO, fetched_at=timezone.now() - timedelta(days=age_days))

        assert purge_expired_youtube_videos() == {"deleted": 0 if kept else 1}
        assert (_ids() == {VIDEO}) is kept

    def test_a_missed_run_still_keeps_youtubes_thirty_days(self):
        # A row reaches the limit just after a daily run, and one run fails.
        assert settings.YOUTUBE_DETAILS_MAX_AGE_DAYS + 2 <= 30


class TestFailures:
    """A key or a quota problem is one log line and ends the run; the rest is
    raised for the task's retry rules. Neither loses what is kept, nor fails
    the save."""

    IDS = [f"{n:011d}" for n in range(60)]

    @pytest.fixture(autouse=True)
    def _what_is_kept(self):
        _known(VIDEO)

    def _one_line(self, caplog) -> logging.LogRecord:
        records = [r for r in caplog.records if r.name == "blog.youtube"]
        assert len(records) == 1
        assert KEY not in records[0].getMessage()
        return records[0]

    def test_no_key_asks_nothing(self, youtube, settings, caplog):
        settings.YOUTUBE_DATA_API_KEY = ""

        fetch_new_youtube_videos(self.IDS)

        assert youtube.call_count == 0
        record = self._one_line(caplog)
        assert record.levelno == logging.WARNING
        assert "YOUTUBE_DATA_API_KEY is not set" in record.getMessage()
        assert _ids() == {VIDEO}

    @pytest.mark.parametrize(
        ("response", "said"),
        [
            (
                refused(400, "badRequest", "API_KEY_INVALID"),
                "(400 API_KEY_INVALID badRequest)",
            ),
            (
                refused(403, "forbidden", "SERVICE_DISABLED"),
                "(403 SERVICE_DISABLED forbidden)",
            ),
            (refused(401, "authError"), "(401 authError)"),
            (answer(403, b"<html>a proxy</html>"), "(403)"),
        ],
    )
    def test_a_refused_key(self, youtube, caplog, response, said):
        youtube.side_effect = [response]

        fetch_new_youtube_videos(self.IDS)

        assert youtube.call_count == 1
        record = self._one_line(caplog)
        assert record.levelno == logging.ERROR
        assert said in record.getMessage()
        assert _ids() == {VIDEO}

    def test_a_key_no_header_can_carry_is_not_quoted(self, settings, caplog):
        settings.YOUTUBE_DATA_API_KEY = f"{KEY}\n"

        fetch_new_youtube_videos(self.IDS)

        assert self._one_line(caplog).levelno == logging.ERROR
        assert KEY not in caplog.text

    @pytest.mark.parametrize("reason", ["quotaExceeded", "dailyLimitExceeded"])
    def test_a_spent_quota(self, youtube, caplog, reason):
        youtube.side_effect = [refused(403, reason)]

        fetch_new_youtube_videos(self.IDS)

        assert youtube.call_count == 1
        record = self._one_line(caplog)
        assert record.levelno == logging.WARNING
        assert "quota" in record.getMessage()
        assert _ids() == {VIDEO}

    @pytest.mark.parametrize(
        "response",
        [
            refused(403, "rateLimitExceeded"),
            refused(403, "userRateLimitExceeded"),
            refused(429, "rateLimitExceeded"),
            refused(503, "backendError"),
            answer(502, b"<html>Bad gateway</html>"),
        ],
    )
    def test_a_passing_failure_is_retried(self, youtube, response):
        youtube.side_effect = [response]

        with pytest.raises(Retry):
            fetch_new_youtube_videos.apply(args=[[OTHER_VIDEO]])

        assert _ids() == {VIDEO}

    def test_an_unreachable_youtube_is_retried(self, youtube):
        youtube.side_effect = [requests.ConnectTimeout("timed out")]

        with pytest.raises(Retry):
            fetch_new_youtube_videos.apply(args=[[OTHER_VIDEO]])

        assert _ids() == {VIDEO}

    def test_a_request_youtube_calls_wrong_is_raised_and_not_retried(
        self, youtube
    ):
        youtube.side_effect = [refused(400, "invalidParameter")]

        with pytest.raises(requests.HTTPError) as raised:
            fetch_new_youtube_videos.apply(args=[[OTHER_VIDEO]])

        assert str(raised.value) == "YouTube answered 400 invalidParameter"
        assert is_permanent_failure(raised.value)
        assert youtube.call_count == 1
