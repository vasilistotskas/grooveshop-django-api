"""A profile photo leaves storage and the caches with its account, and with
its replacement (``user.services.photo_removal``).

Django deletes rows, never files, so an erased customer's photo stayed in
public storage, and so did every photo an account had replaced.
"""

from __future__ import annotations

import io
import os
from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
import requests
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.utils import timezone
from PIL import Image

from core.cache import edge
from core.net.safe_fetch import FetchedResponse
from tenant.storage import TenantFileSystemStorage
from tests.utils.staff import store_tenant
from user import tasks
from user.factories.account import UserAccountFactory
from user.models.photo_removal import PhotoRemoval
from user.services import photo_removal
from user.services.gdpr import anonymise_and_delete_user

User = get_user_model()

pytestmark = pytest.mark.django_db

# Bound before the suite's fixture runs callbacks at once: a photo is removed
# only once the change that dropped it has committed.
_ON_COMMIT = transaction.on_commit

FLUSH = "http://media-stream/admin/cache/flush-tenant"
PURGE = "https://api.cloudflare.com/client/v4/zones/zone-1/purge_cache"
IMAGES = "assets.example.shop/media_stream-image/media/public/"


class _Answer:
    status_code = 200

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return {"success": True}


class _Services:
    """media-stream and Cloudflare, as ``requests.post`` reaches them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.down: set[str] = set()

    def post(self, url, json=None, **kwargs):
        if url in self.down:
            raise requests.ConnectionError("unreachable")
        self.calls.append((url, json))
        return _Answer()


@pytest.fixture
def services(settings):
    settings.MEDIA_STREAM_INTERNAL_URL = "http://media-stream"
    settings.MEDIA_STREAM_INTERNAL_SECRET = "internal-secret"
    settings.MEDIA_STREAM_BASE_URL = "https://assets.example.shop"
    settings.CLOUDFLARE_PLATFORM_ZONE_ID = "zone-1"
    settings.CLOUDFLARE_PLATFORM_API_TOKEN = "cf-token"
    settings.CLOUDFLARE_PLATFORM_ZONE_NAME = "example.shop"
    store_tenant("public")
    fake = _Services()
    with patch("requests.post", side_effect=fake.post):
        yield fake


@pytest.fixture
def committed(monkeypatch, django_capture_on_commit_callbacks):
    """A block whose commit runs what was queued on it."""
    monkeypatch.setattr(transaction, "on_commit", _ON_COMMIT)
    return partial(django_capture_on_commit_callbacks, execute=True)


@pytest.fixture
def storage():
    return User._meta.get_field("image").storage


def _account(**kwargs):
    return UserAccountFactory(num_addresses=0, **kwargs)


def _purged(*names: str) -> tuple[str, dict]:
    return PURGE, {"prefixes": [f"{IMAGES}{name}" for name in names]}


def _removed(*names: str) -> list[tuple[str, dict]]:
    """What the services are told, in this order."""
    return [(FLUSH, {"tenantSchema": "public"}), _purged(*names)]


def test_an_uploaded_photo_gets_a_random_name_and_keeps_its_extension():
    user = _account(image=None)

    user.image.save("Maria Papadopoulou.JPG", ContentFile(b"photo"))

    folder, _, file = user.image.name.rpartition("/")
    stem, _, extension = file.partition(".")
    assert (folder, extension, len(stem)) == ("uploads/users", "jpg", 32)
    assert int(stem, 16) >= 0


def test_erasure_removes_the_photo_and_every_cached_copy(
    services, storage, committed
):
    user = _account()
    name = user.image.name
    assert storage.exists(name)

    with committed():
        anonymise_and_delete_user(user)
        assert storage.exists(name)

    assert not storage.exists(name)
    assert services.calls == _removed(name)
    assert not PhotoRemoval.objects.exists()


def test_a_rolled_back_erasure_keeps_the_photo(services, storage, committed):
    user = _account()

    with committed(), pytest.raises(RuntimeError), transaction.atomic():
        anonymise_and_delete_user(user)
        raise RuntimeError("later step failed")

    assert storage.exists(user.image.name)
    assert services.calls == []
    assert not PhotoRemoval.objects.exists()


def test_a_photo_uploaded_after_the_account_was_loaded_goes_too(
    services, storage, committed
):
    stale = _account()
    current = User.objects.get(pk=stale.pk)
    with committed():
        current.image.save("new.jpg", ContentFile(b"new"))
    newest = current.image.name
    services.calls.clear()

    with committed():
        anonymise_and_delete_user(stale)

    assert not storage.exists(newest)
    assert services.calls == _removed(newest)


def test_a_file_that_cannot_be_removed_stays_recorded_until_it_can(
    services, storage, committed
):
    user = _account()
    name = user.image.name

    with (
        patch.object(
            TenantFileSystemStorage,
            "delete",
            side_effect=PermissionError(13, "denied"),
        ),
        committed(),
    ):
        anonymise_and_delete_user(user)

    assert storage.exists(name)
    assert [r.name for r in PhotoRemoval.objects.all()] == [name]
    assert services.calls == []

    # What the daily sweep runs.
    tasks.remove_profile_photos.apply().get()

    assert not storage.exists(name)
    assert services.calls == _removed(name)
    assert not PhotoRemoval.objects.exists()


@pytest.mark.parametrize(
    ("unreachable", "error"),
    [(FLUSH, requests.ConnectionError), (PURGE, edge.EdgePurgeError)],
)
def test_the_record_stays_until_the_cached_copies_are_dropped(
    services, storage, committed, unreachable, error
):
    user = _account()
    name = user.image.name
    # Recorded, and the run queued on the commit not yet started.
    anonymise_and_delete_user(user)
    services.down.add(unreachable)

    with pytest.raises(error):
        photo_removal.remove_recorded_photos()

    assert [r.name for r in PhotoRemoval.objects.all()] == [name]

    services.down.clear()
    services.calls.clear()
    photo_removal.remove_recorded_photos()

    assert not storage.exists(name)
    assert services.calls == _removed(name)
    assert not PhotoRemoval.objects.exists()


def test_a_replaced_photo_is_removed_and_the_new_one_kept(
    services, storage, committed
):
    user = _account()
    old = user.image.name

    with committed():
        user.image.save("second.png", ContentFile(b"second"))

    assert not storage.exists(old)
    assert storage.exists(user.image.name)
    assert services.calls == _removed(old)


def test_a_cleared_photo_is_removed(services, storage, committed):
    user = _account()
    old = user.image.name

    with committed():
        user.image = None
        user.save(update_fields=["image"])

    assert not storage.exists(old)
    assert services.calls == _removed(old)


def test_saving_something_else_keeps_the_photo(services, storage, committed):
    user = _account()

    with committed():
        user.first_name = "Eleni"
        user.save()
        user.save(update_fields=["first_name"])

    assert storage.exists(user.image.name)
    assert services.calls == []


def test_a_photo_another_account_shows_is_kept(services, storage, committed):
    first = _account()
    second = _account(image=None)
    User.objects.filter(pk=second.pk).update(image=first.image.name)

    with committed():
        anonymise_and_delete_user(first)

    assert storage.exists(first.image.name)
    assert services.calls == []
    assert not PhotoRemoval.objects.exists()


def test_a_file_the_store_carries_is_not_the_accounts_to_remove(
    services, storage, committed
):
    name = storage.save("uploads/demo/portrait.avif", ContentFile(b"demo"))
    user = _account(image=None)
    User.objects.filter(pk=user.pk).update(image=name)

    with committed():
        anonymise_and_delete_user(User.objects.get(pk=user.pk))

    assert storage.exists(name)
    assert not PhotoRemoval.objects.exists()


def test_an_avatar_arriving_after_the_erasure_is_not_saved(
    services, storage, committed
):
    """Saving the account read before the download would insert it again."""
    user = _account()
    png = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(png, "PNG")

    def erased_while_downloading(url, **kwargs):
        with committed():
            anonymise_and_delete_user(User.objects.get(pk=user.pk))
        return FetchedResponse(url, png.getvalue(), "image/png")

    before = set(storage.listdir("uploads/users")[1])

    with patch("user.tasks.safe_fetch", side_effect=erased_while_downloading):
        tasks.download_social_avatar_task.apply(
            args=[user.pk, "https://lh3.googleusercontent.com/a/x"]
        ).get()

    assert not User.objects.filter(pk=user.pk).exists()
    assert set(storage.listdir("uploads/users")[1]) == before - {
        user.image.name.rpartition("/")[2]
    }


def _old_file(storage, name: str) -> str:
    saved = storage.save(name, ContentFile(b"photo"))
    then = (timezone.now() - timedelta(days=2)).timestamp()
    os.utime(storage.path(saved), (then, then))
    return saved


def test_the_command_lists_and_only_removes_when_told(services, storage):
    shown = _old_file(storage, "uploads/users/shown.jpg")
    User.objects.filter(pk=_account(image=None).pk).update(image=shown)
    left = _old_file(storage, "uploads/users/left-behind.jpg")
    # The row naming it may not have committed yet.
    fresh = storage.save("uploads/users/fresh.jpg", ContentFile(b"photo"))
    out = io.StringIO()

    call_command("remove_orphaned_profile_photos", tenant="public", stdout=out)

    assert left in out.getvalue()
    assert shown not in out.getvalue()
    assert fresh not in out.getvalue()
    assert storage.exists(left)
    assert services.calls == []

    call_command(
        "remove_orphaned_profile_photos",
        tenant="public",
        delete=True,
        stdout=io.StringIO(),
    )

    assert not storage.exists(left)
    assert storage.exists(shown)
    assert storage.exists(fresh)
    assert services.calls == _removed(left)


def test_the_command_goes_on_past_a_store_it_cannot_read_and_fails(services):
    store_tenant("photos_first")
    store_tenant("photos_second")
    read: list[str] = []

    def first_cannot_be_read():
        read.append(connection.schema_name)
        if connection.schema_name == "photos_first":
            raise PermissionError(13, "denied")
        return []

    with (
        patch.object(
            photo_removal,
            "orphaned_photos",
            side_effect=first_cannot_be_read,
        ),
        pytest.raises(CommandError, match="photos_first"),
    ):
        call_command(
            "remove_orphaned_profile_photos",
            all_tenants=True,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    assert {"photos_first", "photos_second"} <= set(read)


def test_more_files_than_one_purge_takes_drop_the_whole_stores_images(
    services,
):
    tenant = store_tenant("photos_purge")
    names = [f"uploads/users/{number}.jpg" for number in range(101)]
    images = "assets.example.shop/media_stream-image/media/photos_purge/"

    assert edge.file_media_purges(tenant, names)[0]["prefixes"] == [images]
    assert edge.file_media_purges(tenant, ["uploads/users/Ελ (1).jpg"])[0][
        "prefixes"
    ] == [f"{images}uploads/users/%CE%95%CE%BB%20(1).jpg"]
