"""What YouTube says about the videos the texts of a store embed.

One read of the YouTube Data API, ``videos.list``
(https://developers.google.com/youtube/v3/docs/videos/list): up to 50 ids a
call, one quota unit a call, an API key is enough for public videos. The
answer leaves out an id that is unknown, private or removed.

YouTube's developer policies
(https://developers.google.com/youtube/terms/developer-policies) shape what is
kept. III.E.4.j: "API Clients must look up the Made For Kids status of each
YouTube video that it embeds on its site or app", so ``EmbeddedVideo`` holds
that of every video, in whichever text it stands (``videos.texts``). III.E.4.d:
the data is kept for 30 days, then it is refreshed or deleted, so
``refresh_all`` runs every day and ``purge_expired`` deletes what no run could
refresh in ``YOUTUBE_DETAILS_MAX_AGE_DAYS``. See ``docs/youtube-videos.md``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from http import HTTPStatus
from itertools import batched
from typing import Any

import requests
from django.conf import settings
from django.core import cache as django_cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_tenants import utils as tenant_utils

from core.cache.invalidation import mark_model_stale
from core.retention import delete_in_batches
from videos import texts
from videos.models import EmbeddedVideo, YouTubeVideo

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

_PROBLEM_REPORTED_KEY = "videos:youtube-problem-reported"
# Longer than the daily run takes to reach every store, shorter than the time
# to the next one.
_PROBLEM_REPORTED_SECONDS = 12 * 60 * 60


class NotFetched(Exception):
    """YouTube gives nothing to anybody for now: no key, a key Google
    refuses, or the day's quota spent. No retry helps, and no other request
    would do better."""

    #: What the daily run's first report of it is logged at.
    level = logging.WARNING


class KeyRefused(NotFetched):
    """The key itself is the problem. It does not pass by itself, and after
    ``YOUTUBE_DETAILS_MAX_AGE_DAYS`` nothing is known about any video of any
    store, so it is an ERROR, which alerts, on the first day."""

    level = logging.ERROR


def fetch_unknown(video_ids: Iterable[str]) -> None:
    """Look up the videos of a saved text that this store knows nothing about.

    A key or quota problem is not the news of whoever saves a text, and
    would be said again at every save: the daily run reports it.
    """
    wanted = dict.fromkeys(video_ids)
    _remember(wanted)
    described = details_in_time().filter(video_id__in=wanted)
    for video_id in made_for_kids().keys() & set(
        described.values_list("video_id", flat=True)
    ):
        del wanted[video_id]
    try:
        _update(list(wanted))
    except NotFetched as problem:
        logger.info("YouTube video details not fetched: %s", problem)


def refresh_all() -> None:
    """Bring what the store knows up to date: drop the videos no text embeds
    any more, and look every other one up again, known or not.

    Raises ``NotFetched`` when YouTube gives nothing: the task reports it
    once for the platform (``report_once``), the command to whoever ran it.
    """
    began = timezone.now()
    embedded = texts.embedded_videos()
    _remember(embedded)
    # A video seen after the run began is of a text saved since it was read.
    EmbeddedVideo.objects.filter(seen_at__lt=began).delete()
    YouTubeVideo.objects.exclude(
        video_id__in=EmbeddedVideo.objects.values("video_id")
    ).delete()
    _update(sorted(embedded))


def purge_expired() -> int:
    """Delete what no run could refresh in time: the details, and what is
    known of a video's status. That the store embeds it stays, which is the
    store's own fact and not YouTube's."""
    with transaction.atomic():
        expired = list(
            EmbeddedVideo.objects.select_for_update()
            .filter(checked_at__lt=_oldest_allowed())
            .order_by("video_id")
            .values_list("video_id", flat=True)
        )
        EmbeddedVideo.objects.filter(video_id__in=expired).update(
            made_for_kids=None, checked_at=None
        )
        _purge_answers_with(expired)
    return delete_in_batches(
        YouTubeVideo.objects.filter(fetched_at__lt=_oldest_allowed())
    )


def _oldest_allowed() -> datetime:
    return timezone.now() - timedelta(
        days=settings.YOUTUBE_DETAILS_MAX_AGE_DAYS
    )


def details_in_time() -> QuerySet[YouTubeVideo]:
    """The details that may still be used, whether or not the purge ran."""
    return YouTubeVideo.objects.filter(fetched_at__gte=_oldest_allowed())


def made_for_kids() -> dict[str, bool]:
    """Whether each video of the store is Made For Kids, by id. One that is
    left out is not known: never looked up, not answered about, or looked up
    too long ago to be used."""
    return dict(
        EmbeddedVideo.objects.filter(
            checked_at__gte=_oldest_allowed(), made_for_kids__isnull=False
        ).values_list("video_id", "made_for_kids")
    )


def report_once(problem: NotFetched) -> None:
    """One report for the platform a day: the key and the quota are the same
    for every store, and each store's run meets the same problem."""
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        first = django_cache.cache.add(
            f"{_PROBLEM_REPORTED_KEY}:{type(problem).__name__}",
            True,
            timeout=_PROBLEM_REPORTED_SECONDS,
        )
    logger.log(
        problem.level if first else logging.INFO,
        "YouTube video details not refreshed: %s",
        problem,
    )


def _remember(video_ids: Collection[str]) -> None:
    """Record that a text of the store embeds ``video_ids``."""
    had_one = EmbeddedVideo.objects.exists()
    now = timezone.now()
    # Sorted: two runs lock the rows they share in one order.
    EmbeddedVideo.objects.bulk_create(
        [
            EmbeddedVideo(video_id=video_id, seen_at=now)
            for video_id in sorted(video_ids)
        ],
        update_conflicts=True,
        unique_fields=["video_id"],
        update_fields=["seen_at"],
    )
    if video_ids and not had_one:
        # No signal reports a bulk write. The privacy policy names YouTube
        # from the store's first video on (``page_config.cache_surfaces``).
        mark_model_stale(EmbeddedVideo)


def _purge_answers_with(video_ids: Collection[str]) -> None:
    """Purge what a save of each text that embeds one of ``video_ids``
    would: the cached answers and pages say what was known about it."""
    if not video_ids:
        return
    embedded = texts.embedded_videos()
    for model in {
        model for video_id in video_ids for model in embedded.get(video_id, ())
    }:
        mark_model_stale(model)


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
        raise KeyRefused(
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
        return KeyRefused(f"Google refused YOUTUBE_DATA_API_KEY ({summary})")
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


@transaction.atomic
def _keep(
    asked: Sequence[str],
    items: Sequence[Mapping[str, Any]],
    asked_at: datetime,
) -> None:
    """Store what was answered about the videos ``asked`` for, and forget
    what was known about the rest of them.

    The rows are locked from the read to the writes, so the purge cannot
    delete one that is being kept.
    """
    _keep_details(asked, _usable(items), asked_at)
    _keep_statuses(asked, _statuses(items), asked_at)


def _keep_details(
    asked: Sequence[str],
    answered: Mapping[str, dict[str, Any]],
    asked_at: datetime,
) -> None:
    """Only a change of what is shown is saved, one row at a time: each save
    marks the store's blog pages stale (``blog.cache_surfaces``), and a daily
    run that finds nothing new must not. An unchanged row only moves its
    date, unless it had run out of time: it was hidden, and shows again.
    """
    stored = {
        row.pk: row
        for row in YouTubeVideo.objects.select_for_update()
        .filter(video_id__in=asked)
        .order_by("video_id")
    }
    oldest = _oldest_allowed()
    unchanged = []
    for video_id, details in answered.items():
        row = stored.get(video_id)
        if (
            row
            and row.fetched_at >= oldest
            and all(
                getattr(row, field) == value for field, value in details.items()
            )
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


def _keep_statuses(
    asked: Sequence[str], answered: Mapping[str, bool], asked_at: datetime
) -> None:
    """A video YouTube says nothing about is not known: never ``False``."""
    rows = list(
        EmbeddedVideo.objects.select_for_update()
        .filter(video_id__in=asked)
        .order_by("video_id")
    )
    shown = made_for_kids()
    changed = [
        row.video_id
        for row in rows
        if answered.get(row.video_id) != shown.get(row.video_id)
    ]
    for status in (True, False, None):
        EmbeddedVideo.objects.filter(
            video_id__in=[
                row.video_id
                for row in rows
                if answered.get(row.video_id) is status
            ]
        ).update(made_for_kids=status, checked_at=asked_at)
    _purge_answers_with(changed)


def _statuses(items: Iterable[Mapping[str, Any]]) -> dict[str, bool]:
    """Whether each answered video is Made For Kids, by id. Judged apart from
    its details: a live broadcast has none to show, and plays all the same."""
    found = {}
    for item in items:
        try:
            video_id = item["id"]
            status = item["status"]["madeForKids"]
        except LookupError, TypeError:
            continue
        if isinstance(status, bool):
            found[video_id] = status
    return found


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
