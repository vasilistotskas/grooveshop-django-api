"""Answers of the YouTube Data API's ``videos.list``, in its own shape.

The field names and forms are the reference's
(https://developers.google.com/youtube/v3/docs/videos); the refusals are
what the live API answered an unusable key on 23 December 2026, and the
documented reasons (https://developers.google.com/youtube/v3/docs/core_errors).
"""

import json
from typing import Any

import requests
from django.core.cache import cache

from videos import youtube

VIDEO = "eIiZ-JHL5aw"
OTHER_VIDEO = "dQw4w9WgXcQ"


def embed(
    video_id: str, origin: str = "https://www.youtube.com", query: str = ""
) -> str:
    return (
        f'<p><iframe src="{origin}/embed/{video_id}{query}" width="560" '
        f'height="314" allowfullscreen="allowfullscreen"></iframe></p>'
    )


def forget_reports() -> None:
    """As if no run had reported a problem today."""
    for problem in (youtube.NotFetched, youtube.KeyRefused):
        cache.delete(f"{youtube._PROBLEM_REPORTED_KEY}:{problem.__name__}")


def thumbnail(video_id: str, name: str, width: int, height: int) -> dict:
    return {
        "url": f"https://i.ytimg.com/vi/{video_id}/{name}.jpg",
        "width": width,
        "height": height,
    }


def item(video_id: str, **changes: Any) -> dict[str, Any]:
    """One entry of ``items``. ``changes`` name a field as
    ``snippet__title``; a value of ``None`` leaves the field out."""
    entry: dict[str, Any] = {
        "kind": "youtube#video",
        "etag": "etag",
        "id": video_id,
        "snippet": {
            "publishedAt": "2024-03-05T14:00:12Z",
            "channelId": "UC0000000000000000000000",
            "title": f"Video {video_id}",
            "description": f"About {video_id}\n\nMore & more",
            "thumbnails": {
                "default": thumbnail(video_id, "default", 120, 90),
                "medium": thumbnail(video_id, "mqdefault", 320, 180),
                "high": thumbnail(video_id, "hqdefault", 480, 360),
                "standard": thumbnail(video_id, "sddefault", 640, 480),
                "maxres": thumbnail(video_id, "maxresdefault", 1280, 720),
            },
            "channelTitle": "Channel",
            "categoryId": "28",
            "liveBroadcastContent": "none",
            "localized": {"title": "Localised", "description": "Localised"},
        },
        "contentDetails": {
            "duration": "PT4M13S",
            "dimension": "2d",
            "definition": "hd",
            "caption": "false",
            "licensedContent": True,
            "contentRating": {},
            "projection": "rectangular",
        },
        "status": {
            "uploadStatus": "processed",
            "privacyStatus": "public",
            "license": "youtube",
            "embeddable": True,
            "publicStatsViewable": True,
            "madeForKids": False,
        },
    }
    for path, value in changes.items():
        part, field = path.split("__")
        if value is None:
            del entry[part][field]
        else:
            entry[part][field] = value
    return entry


def answer(status: int, body: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = (
        body if isinstance(body, bytes) else json.dumps(body).encode()
    )
    return response


def listed(*items: dict[str, Any]) -> requests.Response:
    return answer(
        200,
        {
            "kind": "youtube#videoListResponse",
            "etag": "etag",
            "items": list(items),
            "pageInfo": {
                "totalResults": len(items),
                "resultsPerPage": len(items),
            },
        },
    )


def refused(
    status: int, reason: str, detail: str | None = None
) -> requests.Response:
    message = "A message that is not for the log."
    error: dict[str, Any] = {
        "code": status,
        "message": message,
        "errors": [{"message": message, "domain": "global", "reason": reason}],
    }
    if detail:
        error["details"] = [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": detail,
                "domain": "googleapis.com",
            }
        ]
    return answer(status, {"error": error})
