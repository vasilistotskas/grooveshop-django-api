"""What a store keeps about the YouTube videos its texts embed
(``videos.youtube``), from a saved text to the daily refresh and purge."""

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

from blog.models import BlogPost
from core.retry import is_permanent_failure
from tests.utils.youtube import (
    OTHER_VIDEO,
    VIDEO,
    answer,
    embed,
    forget_reports,
    item,
    listed,
    refused,
    thumbnail,
)
from videos.models import EmbeddedVideo, YouTubeVideo
from videos.tasks import (
    fetch_new_youtube_videos,
    purge_expired_youtube_videos,
    refresh_youtube_videos,
)
from videos.youtube import made_for_kids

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

    with patch("videos.youtube.requests.get", side_effect=every_video) as get:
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
    """A video looked up before, at ``fetched_at``, and not Made For Kids."""
    looked_up = values.get("fetched_at", timezone.now())
    EmbeddedVideo.objects.create(
        video_id=video_id,
        made_for_kids=False,
        checked_at=looked_up,
        seen_at=looked_up,
    )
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


def _statuses() -> dict[str, bool | None]:
    return dict(EmbeddedVideo.objects.values_list("video_id", "made_for_kids"))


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

    def test_a_video_whose_details_ran_out_of_time_is(self, youtube):
        _known(VIDEO, fetched_at=timezone.now() - timedelta(days=29))

        _post(el=embed(VIDEO))

        assert _asked(youtube) == [[VIDEO]]
        assert YouTubeVideo.objects.get().fetched_at > (
            timezone.now() - timedelta(minutes=5)
        )

    def test_a_body_without_a_video_queues_nothing(self):
        with patch("videos.signals.fetch_new_youtube_videos") as task:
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


class TestUnusableItem:
    """One odd item is left out and named; everything else goes on."""

    IDS = [f"{n:011d}" for n in range(120)]
    BAD = IDS[7]

    @pytest.mark.parametrize(
        ("changes", "why"),
        [
            ({"snippet__description": None}, "KeyError"),
            ({"status__embeddable": None}, "KeyError"),
            (
                {
                    "snippet__thumbnails": {
                        "high": {"url": "https://i.ytimg.com/vi/x/h.jpg"}
                    }
                },
                "KeyError",
            ),
            ({"snippet__title": f"a{chr(0)}b"}, "ValueError"),
            # Half of a surrogate pair, which JSON can carry.
            ({"snippet__description": chr(0xD800)}, "UnicodeEncodeError"),
            ({"snippet__title": ""}, "name"),
            ({"snippet__title": 7}, "TypeError"),
            ({"snippet__publishedAt": "yesterday"}, "ValueError"),
            ({"snippet__publishedAt": "2024-13-05T14:00:12Z"}, "ValueError"),
            ({"snippet__publishedAt": "2024-03-05T14:00:12"}, "ValueError"),
            ({"contentDetails__duration": "4:13"}, "duration"),
            ({"contentDetails__duration": "PT0S"}, "duration"),
            ({"contentDetails__duration": "PT"}, "duration"),
        ],
        ids=lambda value: (
            value if isinstance(value, str) else next(iter(value))
        ),
    )
    def test_the_other_videos_and_batches_go_on(
        self, youtube, caplog, changes, why
    ):
        self._answer_oddly(youtube, item(self.BAD, **changes))

        fetch_new_youtube_videos(self.IDS)

        self._only_it_is_missing(youtube, caplog, why)

    @pytest.mark.parametrize(
        "url",
        [
            "//i.ytimg.com/a.jpg",
            "http://i.ytimg.com/a.jpg",
            "https://i.ytimg.com:65536/a.jpg",
            "https://i.ytimg.com/" + "a" * 500,
            "",
        ],
    )
    def test_a_thumbnail_the_storefront_would_refuse(
        self, youtube, caplog, url
    ):
        thumbnails = {"high": {"url": url, "width": 480, "height": 360}}
        self._answer_oddly(
            youtube, item(self.BAD, snippet__thumbnails=thumbnails)
        )

        fetch_new_youtube_videos(self.IDS)

        self._only_it_is_missing(youtube, caplog, "thumbnail_url")

    def test_what_was_kept_of_it_goes(self, youtube):
        _known(VIDEO)
        youtube.side_effect = [listed(item(VIDEO, snippet__title=""))]
        _post(slug="kept", el=embed(VIDEO))

        refresh_youtube_videos()

        assert _ids() == set()

    @pytest.mark.parametrize("duration", ["PT1S", "P1D", "P1DT2H3M4S", "PT2H"])
    def test_every_length_youtube_writes_is_kept(self, youtube, duration):
        youtube.side_effect = [
            listed(item(VIDEO, contentDetails__duration=duration))
        ]

        fetch_new_youtube_videos([VIDEO])

        assert YouTubeVideo.objects.get().duration == duration

    def _answer_oddly(self, youtube, odd) -> None:
        def answers(url, *, params, **kwargs):
            return listed(
                *(
                    odd if video_id == self.BAD else item(video_id)
                    for video_id in params["id"].split(",")
                )
            )

        youtube.side_effect = answers

    def _only_it_is_missing(self, youtube, caplog, why) -> None:
        assert len(_asked(youtube)) == 3
        assert _ids() == set(self.IDS) - {self.BAD}
        (record,) = [r for r in caplog.records if r.name == "videos.youtube"]
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f"YouTube's details of video '{self.BAD}' are not usable, it is "
            f"left out ({why})"
        )


class TestDailyRefresh:
    def test_it_fills_a_store_whose_posts_were_there_before(self, youtube):
        with patch("videos.signals.fetch_new_youtube_videos"):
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

    def test_a_video_fetched_while_it_runs_stays(self, youtube):
        """A post saved after the bodies were read: its video is in none of
        them, and its details are newer than the run."""

        def texts_then_a_save():
            _known(VIDEO)
            return {}

        with patch(
            "videos.youtube.texts.embedded_videos",
            side_effect=texts_then_a_save,
        ):
            refresh_youtube_videos()

        assert (_ids(), _statuses()) == ({VIDEO}, {VIDEO: False})


class TestPurge:
    @pytest.mark.parametrize(("age_days", "kept"), [(29, False), (27, True)])
    def test_boundary(self, age_days, kept):
        _known(VIDEO, fetched_at=timezone.now() - timedelta(days=age_days))

        assert purge_expired_youtube_videos() == {"deleted": 0 if kept else 1}
        assert (_ids() == {VIDEO}) is kept
        # That the store embeds it is not YouTube's data, and stays.
        assert _statuses() == {VIDEO: False if kept else None}
        assert made_for_kids() == ({VIDEO: False} if kept else {})

    def test_a_missed_run_still_keeps_youtubes_thirty_days(self):
        # A row reaches the limit just after a daily run, and one run fails.
        assert settings.YOUTUBE_DETAILS_MAX_AGE_DAYS + 2 <= 30


class TestFailures:
    """A key or a quota problem ends the run: said quietly by a save, and once
    a day by the daily run, whatever the number of stores. The rest is raised
    for the task's retry rules. Neither loses what is kept, nor fails the
    save."""

    IDS = [f"{n:011d}" for n in range(60)]
    PROBLEMS = [
        (
            refused(400, "badRequest", "API_KEY_INVALID"),
            (
                "Google refused YOUTUBE_DATA_API_KEY "
                "(400 API_KEY_INVALID badRequest)"
            ),
        ),
        (
            refused(400, "keyInvalid"),
            "Google refused YOUTUBE_DATA_API_KEY (400 keyInvalid)",
        ),
        (
            refused(400, "keyExpired"),
            "Google refused YOUTUBE_DATA_API_KEY (400 keyExpired)",
        ),
        (
            refused(403, "forbidden", "SERVICE_DISABLED"),
            (
                "Google refused YOUTUBE_DATA_API_KEY "
                "(403 SERVICE_DISABLED forbidden)"
            ),
        ),
        (
            refused(401, "authError"),
            "Google refused YOUTUBE_DATA_API_KEY (401 authError)",
        ),
        (
            answer(403, b"<html>a proxy</html>"),
            "Google refused YOUTUBE_DATA_API_KEY (403)",
        ),
        (
            refused(403, "quotaExceeded"),
            "the quota for today is spent (403 quotaExceeded)",
        ),
        (
            refused(403, "dailyLimitExceeded"),
            "the quota for today is spent (403 dailyLimitExceeded)",
        ),
        (answer(429, b""), "the quota for today is spent (429)"),
    ]

    @pytest.fixture(autouse=True)
    def _what_is_kept(self, caplog):
        caplog.set_level(logging.INFO, logger="videos.youtube")
        forget_reports()
        _known(VIDEO)
        yield
        forget_reports()

    def _said(self, caplog) -> list[tuple[int, str]]:
        assert KEY not in caplog.text
        return [
            (record.levelno, record.getMessage())
            for record in caplog.records
            if record.name == "videos.youtube"
        ]

    @pytest.mark.parametrize(("response", "problem"), PROBLEMS)
    def test_a_save_says_it_quietly(self, youtube, caplog, response, problem):
        youtube.side_effect = [response]

        fetch_new_youtube_videos(self.IDS)

        assert youtube.call_count == 1
        assert self._said(caplog) == [
            (logging.INFO, f"YouTube video details not fetched: {problem}")
        ]
        assert _ids() == {VIDEO}

    @pytest.mark.parametrize(("response", "problem"), PROBLEMS)
    def test_the_daily_run_says_it_once(
        self, youtube, caplog, response, problem
    ):
        with patch("videos.signals.fetch_new_youtube_videos"):
            _post(el=embed(VIDEO) + embed(OTHER_VIDEO))
        youtube.side_effect = [response, response]

        # Two stores' runs: the main suite has one schema, so the same twice.
        refresh_youtube_videos()
        refresh_youtube_videos()

        # A key Google refuses needs someone, so it alerts; the day's quota
        # comes back by itself.
        first = (
            logging.ERROR
            if problem.startswith("Google refused")
            else logging.WARNING
        )
        said = f"YouTube video details not refreshed: {problem}"
        assert self._said(caplog) == [(first, said), (logging.INFO, said)]
        assert _ids() == {VIDEO}

    def test_without_a_key_nothing_is_asked(self, youtube, settings, caplog):
        settings.YOUTUBE_DATA_API_KEY = ""

        _post(el=embed(OTHER_VIDEO) + embed(VIDEO))
        refresh_youtube_videos()

        assert youtube.call_count == 0
        problem = "YOUTUBE_DATA_API_KEY is not set"
        assert self._said(caplog) == [
            (logging.INFO, f"YouTube video details not fetched: {problem}"),
            (
                logging.WARNING,
                f"YouTube video details not refreshed: {problem}",
            ),
        ]
        assert _ids() == {VIDEO}

    def test_a_key_no_header_can_carry_is_not_quoted(self, settings, caplog):
        settings.YOUTUBE_DATA_API_KEY = f"{KEY}{chr(10)}"

        fetch_new_youtube_videos(self.IDS)

        assert self._said(caplog) == [
            (
                logging.INFO,
                (
                    "YouTube video details not fetched: YOUTUBE_DATA_API_KEY "
                    "holds characters no header can carry"
                ),
            )
        ]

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
