"""What YouTube says about the videos the posts of a store embed.

One read of the YouTube Data API, ``videos.list``
(https://developers.google.com/youtube/v3/docs/videos/list): up to 50 ids a
call, one quota unit a call, an API key is enough for public videos. The
answer leaves out an id that is unknown, private or removed.

YouTube's developer policies (III.E.4,
https://developers.google.com/youtube/terms/developer-policies) let this data
be kept for 30 days, then it is refreshed or deleted: ``refresh_all`` runs
every day, and ``purge_expired`` deletes what no run could refresh in
``YOUTUBE_DETAILS_MAX_AGE_DAYS``. See ``docs/blog-videos.md``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import timedelta
from http import HTTPStatus
from itertools import batched
from typing import Any

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from blog.models.post import BlogPost, BlogPostTranslation
from blog.models.video import YouTubeVideo
from core.retention import delete_in_batches
from core.utils.embeds import youtube_video_ids
from core.utils.i18n import active_language_code, store_language
from core.utils.sanitize import has_visible_content

logger = logging.getLogger(__name__)

API_URL = "https://youtube.googleapis.com/youtube/v3/videos"
#: The most ids one ``videos.list`` call takes.
MAX_IDS_PER_REQUEST = 50

# Google's names for a failure (``error.errors[].reason`` and
# ``error.details[].reason``): fixed tokens, safe to log, unlike the message.
# https://developers.google.com/youtube/v3/docs/core_errors
_REASON = re.compile(r"\w{1,64}", re.ASCII)
_QUOTA_REASONS = frozenset({"quotaExceeded", "dailyLimitExceeded"})
_RATE_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
# The one refusal of a key that comes as a 400.
_INVALID_KEY_REASON = "API_KEY_INVALID"

# A live broadcast's length until it ends. There is no video to describe yet.
_NO_DURATION = "P0D"


class KeyRefused(Exception):
    """Google does not accept the key for this API. No retry helps."""


class QuotaExhausted(Exception):
    """The project's units for the day are spent (they return at midnight
    Pacific Time). No retry helps before then."""


def fetch_unknown(video_ids: Iterable[str]) -> None:
    """Fetch the videos of a saved post that this store knows nothing about."""
    wanted = dict.fromkeys(video_ids)
    known = YouTubeVideo.objects.filter(video_id__in=wanted).values_list(
        "video_id", flat=True
    )
    for video_id in known:
        del wanted[video_id]
    _update(list(wanted))


def refresh_all() -> None:
    """Bring the store's details up to date: drop those of a video no post
    embeds any more, and read every other one again, known or not."""
    embedded = _embedded_video_ids()
    YouTubeVideo.objects.exclude(video_id__in=embedded).delete()
    _update(sorted(embedded))


def purge_expired() -> int:
    """Delete the details no run could refresh in time."""
    return delete_in_batches(
        YouTubeVideo.objects.filter(
            fetched_at__lt=timezone.now()
            - timedelta(days=settings.YOUTUBE_DETAILS_MAX_AGE_DAYS)
        )
    )


def videos_of(post: BlogPost) -> list[YouTubeVideo]:
    """The videos of the body a reader of ``post`` gets, in its order,
    without those nothing is known about."""
    video_ids = youtube_video_ids(_body_shown(post))
    if not video_ids:
        return []
    known = YouTubeVideo.objects.in_bulk(video_ids)
    return [known[video_id] for video_id in video_ids if video_id in known]


def _body_shown(post: BlogPost) -> str | None:
    """The body in the language asked for. A post not written in it shows in
    the store's language, else in any it has: the storefront's rule
    (``extractTranslated``, ``app/utils/translate.ts``)."""
    written = {
        translation.language_code: translation
        for translation in post.translations.all()
        if any(
            has_visible_content(getattr(translation, field))
            for field in translation.get_translated_fields()
        )
    }
    for language in (active_language_code(), store_language(), *written):
        if language in written:
            return written[language].body
    return None


def _embedded_video_ids() -> set[str]:
    """Every video a post of this store embeds, in any language, drafts and
    scheduled posts included: their details are there when they go live."""
    bodies = BlogPostTranslation.objects.filter(
        body__contains="<iframe"
    ).values_list("body", flat=True)
    return {
        video_id
        for body in bodies.iterator()
        for video_id in youtube_video_ids(body)
    }


def _update(video_ids: Sequence[str]) -> None:
    """Ask YouTube about ``video_ids`` and keep what it answers.

    A key that is missing or refused, and a quota that is spent, are one log
    line and end the run: every further call would meet the same answer. Any
    other failure is raised, for the task's retry rules (``core.retry``).
    """
    if not video_ids:
        return
    if not settings.YOUTUBE_DATA_API_KEY:
        logger.warning(
            "YouTube video details not fetched: YOUTUBE_DATA_API_KEY is not set"
        )
        return
    try:
        for batch in batched(video_ids, MAX_IDS_PER_REQUEST, strict=False):
            asked_at = timezone.now()
            _keep(batch, _fetch(batch), asked_at)
    except KeyRefused as refusal:
        logger.error(
            "YouTube video details not fetched: Google refused "
            "YOUTUBE_DATA_API_KEY (%s)",
            refusal,
        )
    except QuotaExhausted:
        logger.warning(
            "YouTube video details not fetched: the YouTube Data API quota "
            "for today is spent"
        )


def _fetch(video_ids: Sequence[str]) -> list[dict[str, Any]]:
    """The ``items`` of one ``videos.list`` call."""
    try:
        response = requests.get(
            API_URL,
            params={
                "part": "snippet,contentDetails,status",
                "id": ",".join(video_ids),
            },
            # In a header, as Google recommends: an address ends up in logs
            # and in every exception about the request.
            headers={"X-goog-api-key": settings.YOUTUBE_DATA_API_KEY},
            timeout=settings.YOUTUBE_DATA_API_TIMEOUT_SECONDS,
            # ``requests`` would send the key on to wherever it is redirected.
            allow_redirects=False,
        )
    except requests.exceptions.InvalidHeader:
        # Its message quotes the value.
        raise KeyRefused("it holds characters no header can carry") from None
    if response.status_code != HTTPStatus.OK:
        raise _failure(response)
    return response.json()["items"]


def _failure(response: requests.Response) -> Exception:
    status = response.status_code
    reasons = _reasons(response)
    summary = " ".join([str(status), *sorted(reasons)])
    if reasons & _QUOTA_REASONS:
        return QuotaExhausted(summary)
    if reasons & _RATE_REASONS:
        # A 403 that asks us to wait and try again. Without a response, so
        # that ``core.retry`` does not read the 403 as final.
        return requests.HTTPError(f"YouTube answered {summary}")
    if (
        status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        or _INVALID_KEY_REASON in reasons
    ):
        return KeyRefused(summary)
    return requests.HTTPError(f"YouTube answered {summary}", response=response)


def _reasons(response: requests.Response) -> set[str]:
    """Google's names for the failure, none when the body is not its own (a
    proxy's page)."""
    try:
        error = response.json()["error"]
        entries = [*error.get("errors", ()), *error.get("details", ())]
        reasons = [entry.get("reason") for entry in entries]
    except ValueError, KeyError, TypeError, AttributeError:
        return set()
    return {
        reason
        for reason in reasons
        if isinstance(reason, str) and _REASON.fullmatch(reason)
    }


def _keep(
    asked: Sequence[str], items: Iterable[Mapping[str, Any]], asked_at
) -> None:
    """Store what was answered about the videos ``asked`` for and delete the
    rest of them.

    Only a real change is saved, one row at a time: each save marks the
    store's blog pages stale (``blog.cache_surfaces``), and a daily run that
    finds nothing new must not. An unchanged row only moves its date.
    """
    answered = {
        item["id"]: details
        for item in items
        if (details := _details(item)) is not None
    }
    stored = YouTubeVideo.objects.in_bulk(asked)
    unchanged = []
    for video_id, details in answered.items():
        row = stored.get(video_id)
        if row and all(
            getattr(row, field) == value for field, value in details.items()
        ):
            unchanged.append(video_id)
        else:
            YouTubeVideo.objects.update_or_create(
                video_id=video_id,
                defaults={**details, "fetched_at": asked_at},
            )
    YouTubeVideo.objects.filter(video_id__in=unchanged).update(
        fetched_at=asked_at
    )
    YouTubeVideo.objects.filter(
        video_id__in=[
            video_id for video_id in asked if video_id not in answered
        ]
    ).delete()


def _details(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """The columns of one answered video, or ``None`` for one a page must not
    describe: its owner does not let other sites play it, it is a broadcast
    that has not ended (no length yet), or it has no thumbnail, which a search
    engine requires."""
    snippet = item["snippet"]
    duration = item["contentDetails"].get("duration", _NO_DURATION)
    thumbnails = snippet.get("thumbnails")
    if (
        not item["status"]["embeddable"]
        or duration == _NO_DURATION
        or not thumbnails
    ):
        return None
    return {
        "name": snippet["title"],
        "description": snippet["description"],
        # The largest one: which sizes exist differs per video.
        "thumbnail_url": max(
            thumbnails.values(), key=lambda thumbnail: thumbnail["width"]
        )["url"],
        "published_at": parse_datetime(snippet["publishedAt"]),
        "duration": duration,
    }
