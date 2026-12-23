"""What the profile photo tests share: media-stream and Cloudflare as the code
reaches them, and the accounts, records and runs they check."""

from __future__ import annotations

import io
from datetime import timedelta
from unittest.mock import patch

import requests
from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image

from user import tasks
from user.factories.account import UserAccountFactory
from user.models.photo_removal import PhotoRemoval

#: How long after a file went its images are purged: the 5 minutes
#: media-stream may still hand out a copy, and 5 of margin.
PURGE_DELAY = timedelta(minutes=10)
#: When the run that purges is queued for: after that, however its timer drifts.
PURGE_RUN_DELAY = timedelta(minutes=10, seconds=30)
PURGE = "https://api.cloudflare.com/client/v4/zones/zone-1/purge_cache"
IMAGES = "assets.example.shop/media_stream-image/media/public/"


class _Answer:
    status_code = 200

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return {"success": True}


class Services:
    """media-stream and Cloudflare, as ``requests.post`` reaches them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.down: set[str] = set()

    def post(self, url, json=None, **kwargs):
        if url in self.down:
            raise requests.ConnectionError("unreachable")
        self.calls.append((url, json))
        return _Answer()


def account(**kwargs):
    return UserAccountFactory(num_addresses=0, **kwargs)


def purged(*names: str) -> tuple[str, dict]:
    return PURGE, {"prefixes": [f"{IMAGES}{name}" for name in names]}


def recorded() -> set[str]:
    return set(PhotoRemoval.objects.values_list("name", flat=True))


def upload(user, width: int, height: int) -> None:
    """Give *user* a photo of this size, as the API and the admin do."""
    png = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(png, "PNG")
    user.image = ContentFile(png.getvalue(), name="photo.png")
    user.save()


def daily_run() -> dict:
    return tasks.remove_profile_photos.apply().get()


def run_after(wait: timedelta) -> dict:
    """The run *wait* from now."""
    now = timezone.now() + wait
    with patch.object(timezone, "now", return_value=now):
        return daily_run()
