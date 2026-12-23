"""What the profile photo tests share: media-stream and Cloudflare as the code
reaches them, and the accounts, records and runs they check."""

from __future__ import annotations

import io
import json as jsonlib

import requests
from django.core.files.base import ContentFile
from PIL import Image

from user import tasks
from user.factories.account import UserAccountFactory
from user.models.photo_removal import PhotoRemoval

FLUSH = "http://media-stream/admin/cache/flush-files"
PURGE = "https://api.cloudflare.com/client/v4/zones/zone-1/purge_cache"
IMAGES = "assets.example.shop/media_stream-image/media/public/"


def _answer(url: str, status: int) -> requests.Response:
    response = requests.Response()
    response.url = url
    response.status_code = status
    response._content = jsonlib.dumps({"success": status == 200}).encode()
    return response


class Services:
    """media-stream and Cloudflare, as ``requests.post`` reaches them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.down: set[str] = set()
        #: What each next call to a URL is answered; 200 once they are used up.
        self.statuses: dict[str, list[int]] = {}

    def post(self, url, json=None, **kwargs):
        if url in self.down:
            raise requests.ConnectionError("unreachable")
        self.calls.append((url, json))
        queued = self.statuses.get(url)
        return _answer(url, queued.pop(0) if queued else 200)


def account(**kwargs):
    return UserAccountFactory(num_addresses=0, **kwargs)


def purged(*names: str) -> tuple[str, dict]:
    return PURGE, {"prefixes": [f"{IMAGES}{name}" for name in names]}


def flushed(*names: str) -> tuple[str, dict]:
    return FLUSH, {"tenantSchema": "public", "files": [*names]}


def removed(*names: str) -> list[tuple[str, dict]]:
    """What the services are told, in this order."""
    return [flushed(*names), purged(*names)]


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
