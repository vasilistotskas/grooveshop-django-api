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
from datetime import datetime, timedelta
from http import HTTPStatus
from itertools import batched
from typing import Any

import requests
from django.conf import settings
from django.core import cache as django_cache
from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_tenants import utils as tenant_utils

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
# The refusals of a key that come as a 400: the first is what the API answers
# (read on 23 December 2026), the others what its reference lists.
_KEY_REASONS = frozenset({"API_KEY_INVALID", "keyInvalid", "keyExpired"})

# A live broadcast's length until it ends. There is no video to describe yet.
_NO_DURATION = "P0D"

_PROBLEM_REPORTED_KEY = "blog:youtube-problem-reported"
# Longer than the daily run takes to reach every store, shorter than the time
# to the next one.
_PROBLEM_REPORTED_SECONDS = 12 * 60 * 60


class NotFetched(Exception):
    """YouTube gives nothing to anybody for now: no key, a key Google
    refuses, or the day's quota spent. No retry helps, and no other request
    would do better."""


def fetch_unknown(video_ids: Iterable[str]) -> None:
    """Fetch the videos of a saved post that this store knows nothing about.

    A key or quota problem is not the news of whoever saves a post, and
    would be said again at every save: the daily run reports it.
    """
    wanted = dict.fromkeys(video_ids)
    known = _in_time().filter(video_id__in=wanted)
    for video_id in known.values_list("video_id", flat=True):
        del wanted[video_id]
    try:
        _update(list(wanted))
    except NotFetched as problem:
        logger.info("YouTube video details not fetched: %s", problem)


def refresh_all() -> None:
    """Bring the store's details up to date: drop those of a video no post
    embeds any more, and read every other one again, known or not."""
    began = timezone.now()
    embedded = _embedded_video_ids()
    # A row newer than the run is of a post saved since the bodies were read.
    YouTubeVideo.objects.exclude(video_id__in=embedded).filter(
        fetched_at__lt=began
    ).delete()
    try:
        _update(sorted(embedded))
    except NotFetched as problem:
        _report_once(problem)


def purge_expired() -> int:
    """Delete the details no run could refresh in time."""
    return delete_in_batches(
        YouTubeVideo.objects.filter(fetched_at__lt=_oldest_allowed())
    )


def _oldest_allowed() -> datetime:
    return timezone.now() - timedelta(
        days=settings.YOUTUBE_DETAILS_MAX_AGE_DAYS
    )


def _in_time() -> QuerySet[YouTubeVideo]:
    """The details that may still be used, whether or not the purge ran."""
    return YouTubeVideo.objects.filter(fetched_at__gte=_oldest_allowed())


def _report_once(problem: NotFetched) -> None:
    """One WARNING for the platform a day: the key and the quota are the
    same for every store, and each store's run meets the same problem."""
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        first = django_cache.cache.add(
            _PROBLEM_REPORTED_KEY, True, timeout=_PROBLEM_REPORTED_SECONDS
        )
    logger.log(
        logging.WARNING if first else logging.INFO,
        "YouTube video details not refreshed: %s",
        problem,
    )


def videos_of(post: BlogPost) -> list[YouTubeVideo]:
    """The videos of the body a reader of ``post`` gets, in its order,
    without those nothing is known about."""
    video_ids = youtube_video_ids(_body_shown(post))
    if not video_ids:
        return []
    known = _in_time().in_bulk(video_ids)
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

    Raises ``NotFetched`` for a key or quota problem. Any other failure is
    raised as it is, for the task's retry rules (``core.retry``).
    """
    if not video_ids:
        return
    if not settings.YOUTUBE_DATA_API_KEY:
        raise NotFetched("YOUTUBE_DATA_API_KEY is not set")
    for batch in batched(video_ids, MAX_IDS_PER_REQUEST, strict=False):
        asked_at = timezone.now()
        _keep(batch, _fetch(batch), asked_at)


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
        raise NotFetched(
            "YOUTUBE_DATA_API_KEY holds characters no header can carry"
        ) from None
    if response.status_code != HTTPStatus.OK:
        raise _failure(response)
    return response.json()["items"]


def _failure(response: requests.Response) -> Exception:
    status = response.status_code
    reasons = _reasons(response)
    summary = " ".join([str(status), *sorted(reasons)])
    if reasons & _RATE_REASONS:
        # It asks us to wait and try again. Without a response, so that
        # ``core.retry`` does not read a 403 as final.
        return requests.HTTPError(f"YouTube answered {summary}")
    # A 429 that does not say it is the rate is the day's quota: retrying it
    # within minutes would only fail.
    if reasons & _QUOTA_REASONS or status == HTTPStatus.TOO_MANY_REQUESTS:
        return NotFetched(f"the quota for today is spent ({summary})")
    if (
        status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        or reasons & _KEY_REASONS
    ):
        return NotFetched(f"Google refused YOUTUBE_DATA_API_KEY ({summary})")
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
    answered = _usable(items)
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


def _usable(items: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The columns of each answered video a page may describe, by id.

    Each item is judged by itself: one that lacks a field or holds a value
    the model refuses is left out with a WARNING, and the others are kept.
    """
    usable = {}
    for item in items:
        video_id = None
        try:
            video_id = item["id"]
            details = _details(item)
            if details is None:
                continue
            YouTubeVideo(
                video_id=video_id, fetched_at=timezone.now(), **details
            ).full_clean(validate_unique=False)
        except ValidationError as error:
            why = ", ".join(sorted(error.message_dict))
        except (LookupError, TypeError, ValueError, AttributeError) as error:
            why = type(error).__name__
        else:
            usable[video_id] = details
            continue
        # Never YouTube's own text: the names of our columns, or the error's.
        logger.warning(
            "YouTube's details of video %r are not usable, it is left out (%s)",
            video_id,
            why,
        )
    return usable


def _storable(text: str) -> str:
    """``text``, refused with a ``ValueError`` when PostgreSQL cannot hold
    it: a NUL, or half of a surrogate pair."""
    if "\0" in text:
        raise ValueError("a NUL character")
    text.encode()
    return text


def _instant(value: str) -> datetime:
    moment = parse_datetime(value)
    if moment is None or timezone.is_naive(moment):
        raise ValueError("not a date with its offset")
    return moment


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
        "name": _storable(snippet["title"]),
        "description": _storable(snippet["description"]),
        # The largest one: which sizes exist differs per video.
        "thumbnail_url": _storable(
            max(thumbnails.values(), key=lambda thumbnail: thumbnail["width"])[
                "url"
            ]
        ),
        "published_at": _instant(snippet["publishedAt"]),
        "duration": duration,
    }
