"""A profile photo leaves storage and the caches with its account, and, on
the next daily run, once the account replaced it
(``user.services.photo_removal``).

Django deletes rows, never files, so an erased customer's photo stayed in
public storage, and so did every photo an account had replaced.
"""

from __future__ import annotations

import io
import logging
import os
from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
import requests
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from PIL import Image

from core.cache import edge
from core.net.safe_fetch import FetchedResponse
from core.unreferenced_files import survey
from tenant.models import Tenant, TenantDomain
from tenant.storage import TenantFileSystemStorage
from tests.utils.concurrency import in_thread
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


def _recorded() -> set[str]:
    return set(PhotoRemoval.objects.values_list("name", flat=True))


def _upload(user, width: int, height: int) -> None:
    """Give *user* a photo of this size, as the API and the admin do."""
    png = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(png, "PNG")
    user.image = ContentFile(png.getvalue(), name="photo.png")
    user.save()


def _daily_run() -> dict:
    return tasks.remove_profile_photos.apply().get()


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
    first = stale.image.name
    current = User.objects.get(pk=stale.pk)
    with committed():
        current.image.save("new.jpg", ContentFile(b"new"))
    newest = current.image.name

    with committed():
        anonymise_and_delete_user(stale)

    assert not storage.exists(newest)
    assert services.calls == _removed(first, newest)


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

    _daily_run()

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
    # The media service is not asked for what it dropped already.
    assert services.calls == (
        _removed(name) if unreachable == FLUSH else [_purged(name)]
    )
    assert not PhotoRemoval.objects.exists()


def test_a_later_photo_is_flushed_and_an_earlier_one_is_not_flushed_alone(
    services, committed
):
    """A flush drops every image the store has cached, so only a photo the
    media service was not asked for yet costs one."""
    first, second = _account(), _account()
    services.down.add(PURGE)
    anonymise_and_delete_user(first)
    with pytest.raises(edge.EdgePurgeError):
        photo_removal.remove_recorded_photos()
    with pytest.raises(edge.EdgePurgeError):
        photo_removal.remove_recorded_photos()
    assert services.calls == [(FLUSH, {"tenantSchema": "public"})]

    services.down.clear()
    services.calls.clear()
    anonymise_and_delete_user(second)
    photo_removal.remove_recorded_photos()

    assert services.calls == _removed(first.image.name, second.image.name)
    assert _recorded() == set()


def test_a_photo_recorded_again_is_flushed_again(services, storage):
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)
    services.down.add(PURGE)
    with pytest.raises(edge.EdgePurgeError):
        photo_removal.remove_recorded_photos()
    assert PhotoRemoval.objects.get().media_flushed_at is not None

    photo_removal.record_photo_removal(name)
    services.down.clear()
    services.calls.clear()
    photo_removal.remove_recorded_photos()

    assert services.calls == _removed(name)
    assert _recorded() == set()


def test_a_photo_recorded_again_during_the_flush_is_not_marked_flushed(
    services,
):
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)

    def recorded_again(schema_name):
        photo_removal.record_photo_removal(name)
        return True

    with patch(
        "tenant.media_flush.flush_tenant_media", side_effect=recorded_again
    ):
        counts = photo_removal.remove_recorded_photos()

    assert PhotoRemoval.objects.get().media_flushed_at is None
    assert counts == {"removed": 0, "kept": 1}


def test_a_shared_photo_recorded_again_during_the_run_is_counted_as_kept(
    services, storage
):
    shared = _account().image.name
    other = "uploads/users/other.jpg"
    photo_removal.record_photo_removal(shared)
    photo_removal.record_photo_removal(other)
    delete = storage.delete

    # The shared record is read and set aside before this file is removed.
    def recorded_again(name):
        photo_removal.record_photo_removal(shared)
        delete(name)

    with patch.object(
        TenantFileSystemStorage, "delete", side_effect=recorded_again
    ):
        counts = photo_removal.remove_recorded_photos()

    assert counts == {"removed": 1, "kept": 1}
    assert _recorded() == {shared}


def test_replaced_and_cleared_photos_wait_for_the_daily_run(
    services, storage, committed
):
    """A customer can change a photo at will, and removing one drops every
    image the store has cached: one flush a day, however many changed."""
    first, second = _account(), _account()
    replaced, cleared = first.image.name, second.image.name

    with committed():
        first.image.save("second.png", ContentFile(b"second"))
        second.image = None
        second.save(update_fields=["image"])

    assert services.calls == []
    assert storage.exists(replaced)
    assert _recorded() == {replaced, cleared}

    _daily_run()

    assert not storage.exists(replaced)
    assert not storage.exists(cleared)
    assert storage.exists(first.image.name)
    assert services.calls == _removed(replaced, cleared)
    assert _recorded() == set()


def test_erasure_takes_the_photos_the_account_had_replaced_too(
    services, storage, committed
):
    user = _account()
    old = user.image.name
    with committed():
        user.image.save("second.png", ContentFile(b"second"))
    newest = user.image.name

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(old)
    assert not storage.exists(newest)
    assert services.calls == _removed(old, newest)


@pytest.mark.parametrize("update_fields", [None, ["image", "first_name"]])
def test_a_stale_save_keeps_the_photo_uploaded_meanwhile(
    services, storage, committed, update_fields
):
    user = _account()
    old = user.image.name
    stale = User.objects.get(pk=user.pk)
    with committed():
        _upload(user, 30, 20)
    newest = user.image.name

    with committed():
        stale.first_name = "Eleni"
        stale.save(update_fields=update_fields)
    _daily_run()

    stored = User.objects.get(pk=user.pk)
    assert (stored.first_name, stored.image.name) == ("Eleni", newest)
    assert (stored.image_width, stored.image_height) == (30, 20)
    assert storage.exists(newest)
    assert not storage.exists(old)


def test_a_photo_changed_on_a_stale_account_removes_the_one_it_replaced(
    services, committed
):
    user = _account()
    first = user.image.name
    stale = User.objects.get(pk=user.pk)
    with committed():
        _upload(user, 3, 2)
        _upload(stale, 5, 4)

    stored = User.objects.get(pk=user.pk)
    assert stored.image.name == stale.image.name
    assert (stored.image_width, stored.image_height) == (5, 4)
    assert _recorded() == {first, user.image.name}


def test_a_photo_set_on_an_account_loaded_without_it_removes_the_old_one(
    services, committed
):
    user = _account()
    partial_row = User.objects.only("email").get(pk=user.pk)
    with committed():
        partial_row.image = None
        partial_row.save()

    assert not User.objects.get(pk=user.pk).image
    assert _recorded() == {user.image.name}


def test_refreshing_an_account_takes_its_stored_photo_as_its_own(
    services, committed
):
    user = _account()
    stale = User.objects.get(pk=user.pk)
    with committed():
        user.image.save("second.png", ContentFile(b"second"))
        stale.refresh_from_db()
        user.image.save("third.png", ContentFile(b"third"))
        stale.save()

    assert User.objects.get(pk=user.pk).image.name == user.image.name


def test_a_photo_whose_save_was_rolled_back_is_written_by_the_next(
    services, committed
):
    user = _account()
    old = user.image.name
    with committed(), pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        raise RuntimeError("later step failed")
    assert User.objects.get(pk=user.pk).image.name == old

    with committed():
        user.save()

    assert User.objects.get(pk=user.pk).image.name == user.image.name != old
    assert _recorded() == {old}


def test_a_photo_refreshed_before_a_rollback_is_written_by_the_next(
    services, committed
):
    user = _account()
    old = user.image.name
    with committed(), pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        user.refresh_from_db()
        raise RuntimeError("later step failed")
    assert User.objects.get(pk=user.pk).image.name == old

    with committed():
        user.save()

    assert User.objects.get(pk=user.pk).image.name == second
    assert _recorded() == {old}


@pytest.mark.django_db(transaction=True)
def test_a_refresh_after_a_rollback_takes_the_stored_photo_as_its_own(
    services,
):
    user = _account()
    with pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        raise RuntimeError("later step failed")
    user.refresh_from_db()
    other = User.objects.get(pk=user.pk)
    other.image.save("third.png", ContentFile(b"third"))

    user.save()

    assert User.objects.get(pk=user.pk).image.name == other.image.name


def test_update_fields_given_as_a_generator_writes_every_field_named(
    services, committed
):
    user = _account()
    old = user.image.name

    with committed():
        user.first_name = "Eleni"
        user.image = ContentFile(b"new", name="new.jpg")
        user.save(update_fields=(name for name in ["first_name", "image"]))

    stored = User.objects.get(pk=user.pk)
    assert (stored.first_name, stored.image.name) == ("Eleni", user.image.name)
    assert _recorded() == {old}


def test_a_photo_set_and_cleared_in_one_transaction_is_cleared(
    services, storage, committed
):
    """Loaded without a photo, the account ends as it was loaded."""
    user = User.objects.get(pk=_account(image=None).pk)
    with committed(), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        user.image = None
        user.save()

    assert not User.objects.get(pk=user.pk).image
    assert _recorded() == {second}

    _daily_run()

    assert not storage.exists(second)


def test_a_photo_put_back_in_one_transaction_is_the_one_kept(
    services, storage, committed
):
    user = User.objects.get(pk=_account().pk)
    old = user.image.name
    with committed(), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        user.image = old
        user.save()

    assert User.objects.get(pk=user.pk).image.name == old

    _daily_run()

    assert storage.exists(old)
    assert not storage.exists(second)
    assert _recorded() == set()


def test_a_photo_whose_savepoint_was_rolled_back_is_written_by_the_next(
    services, committed
):
    user = User.objects.get(pk=_account().pk)
    old = user.image.name
    with committed(), transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        second = user.image.name
        with pytest.raises(RuntimeError), transaction.atomic():
            user.image.save("third.png", ContentFile(b"third"))
            raise RuntimeError("later step failed")
        user.save()

    assert User.objects.get(pk=user.pk).image.name == user.image.name != second
    assert _recorded() == {old, second}


def test_a_photo_is_not_replaced_when_its_removal_cannot_be_recorded(
    services, storage
):
    user = _account()
    old = user.image.name
    new = storage.save("uploads/users/new.jpg", ContentFile(b"new"))

    user.image = new
    with (
        patch.object(
            photo_removal,
            "record_photo_removal",
            side_effect=DatabaseError("lock timeout"),
        ),
        pytest.raises(DatabaseError, match="lock timeout"),
    ):
        user.save()

    assert User.objects.get(pk=user.pk).image.name == old


@pytest.mark.parametrize("with_a_photo", [False, True])
def test_saving_an_account_erased_meanwhile_does_not_bring_it_back(
    services, committed, with_a_photo
):
    user = _account()
    stale = User.objects.get(pk=user.pk)
    with committed():
        anonymise_and_delete_user(user)

    if with_a_photo:
        stale.image = None
    with pytest.raises(User.NotUpdated), transaction.atomic():
        stale.save()

    assert not User.objects.filter(pk=stale.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_the_photo_a_concurrent_upload_stored_is_the_one_recorded(services):
    """The other upload commits while this save waits for the row: what this
    save replaces is that photo, not the one it could read before."""
    user = _account()
    first = user.image.name
    stale = User.objects.get(pk=user.pk)
    failures: list[BaseException] = []

    with transaction.atomic():
        user.image.save("second.png", ContentFile(b"second"))
        other = in_thread(
            lambda: stale.image.save("third.png", ContentFile(b"third")),
            failures,
        )
        waited = other.blocked_within(10)
    other.finish(30)

    assert failures == []
    assert waited
    assert User.objects.get(pk=user.pk).image.name == stale.image.name
    assert _recorded() == {first, user.image.name}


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


def test_a_shared_photo_whose_last_account_goes_during_the_run_is_removed(
    services, storage, committed
):
    """The run set the photo aside for the account that showed it; that
    account's erasure records it again, and the run must not drop that."""
    first, last, other = _account(), _account(image=None), _account()
    shared = first.image.name
    User.objects.filter(pk=last.pk).update(image=shared)
    anonymise_and_delete_user(first)
    anonymise_and_delete_user(other)

    def last_account_goes(schema_name):
        anonymise_and_delete_user(User.objects.get(pk=last.pk))
        return True

    with patch(
        "tenant.media_flush.flush_tenant_media", side_effect=last_account_goes
    ):
        photo_removal.remove_recorded_photos()

    assert storage.exists(shared)
    assert _recorded() == {shared}

    _daily_run()

    assert not storage.exists(shared)
    assert _recorded() == set()


@pytest.mark.django_db(transaction=True)
def test_the_run_waits_for_a_photo_being_recorded_again(services, storage):
    first, last = _account(), _account(image=None)
    shared = first.image.name
    User.objects.filter(pk=last.pk).update(image=shared)
    photo_removal.record_photo_removal(shared)
    failures: list[BaseException] = []

    # The erasure's own run is not what is tested.
    with (
        patch.object(tasks.remove_profile_photos, "apply_async"),
        transaction.atomic(),
    ):
        User.objects.filter(pk=first.pk).delete()
        run = in_thread(photo_removal.remove_recorded_photos, failures)
        waited = run.blocked_within(10)
    run.finish(30)

    assert failures == []
    assert waited
    assert storage.exists(shared)
    assert _recorded() == {shared}


def _unset(settings, *names: str) -> None:
    for name in names:
        setattr(settings, name, "")


def _own_assets_host(domain: str) -> None:
    TenantDomain.objects.create(
        tenant=Tenant.objects.get(schema_name="public"),
        domain=domain,
        is_primary=False,
    )


_CLOUDFLARE = (
    "CLOUDFLARE_PLATFORM_ZONE_ID",
    "CLOUDFLARE_PLATFORM_API_TOKEN",
    "CLOUDFLARE_PLATFORM_ZONE_NAME",
)


@pytest.mark.parametrize(
    ("unset", "missed"),
    [
        ("MEDIA_STREAM_INTERNAL_SECRET", "the media service"),
        ("CLOUDFLARE_PLATFORM_API_TOKEN", "assets.example.shop"),
        ("own zone's token", "assets.own.example"),
    ],
)
def test_the_record_stays_while_a_copy_could_not_be_purged(
    services, storage, committed, settings, caplog, unset, missed
):
    if unset == "own zone's token":
        _own_assets_host(missed)
        Tenant.objects.filter(schema_name="public").update(
            cloudflare_zone_id="b" * 32
        )
    else:
        _unset(settings, unset)
    user = _account()
    name = user.image.name

    with (
        caplog.at_level(logging.ERROR, "user.services.photo_removal"),
        committed(),
    ):
        anonymise_and_delete_user(user)

    assert not storage.exists(name)
    record = PhotoRemoval.objects.get()
    assert record.name == name
    [error] = [
        entry.getMessage()
        for entry in caplog.records
        if entry.levelno == logging.ERROR
    ]
    assert f"removals {record.pk} " in error
    assert missed in error
    assert name not in error


def test_cloudflare_is_purged_only_after_the_media_service_dropped_its_copies(
    services, committed, settings
):
    """The edge would fetch the copy the media service still holds."""
    secret = settings.MEDIA_STREAM_INTERNAL_SECRET
    settings.MEDIA_STREAM_INTERNAL_SECRET = ""
    user = _account()
    name = user.image.name

    with committed():
        anonymise_and_delete_user(user)

    assert services.calls == []
    assert _recorded() == {name}

    settings.MEDIA_STREAM_INTERNAL_SECRET = secret
    _daily_run()

    assert services.calls == _removed(name)
    assert _recorded() == set()


def test_an_own_assets_host_without_a_zone_has_nothing_to_purge(
    services, storage, committed
):
    """The store's host is then not behind our Cloudflare."""
    _own_assets_host("assets.own.example")
    user = _account()

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(user.image.name)
    assert services.calls == _removed(user.image.name)
    assert _recorded() == set()


@pytest.mark.parametrize(
    "unset",
    [_CLOUDFLARE, (*_CLOUDFLARE, "MEDIA_STREAM_INTERNAL_SECRET")],
    ids=["no Cloudflare", "no Cloudflare and no media service"],
)
def test_no_record_stays_where_there_is_no_cloudflare(
    services, storage, committed, settings, unset
):
    _unset(settings, *unset)
    user = _account()

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(user.image.name)
    assert _recorded() == set()


def test_a_missing_media_folder_is_a_failure_not_an_empty_one(
    services, settings, tmp_path
):
    photo_removal.record_photo_removal("uploads/users/a.jpg")
    settings.MEDIA_ROOT = str(tmp_path / "not-mounted")

    with pytest.raises(FileNotFoundError):
        _daily_run()
    with pytest.raises(CommandError, match="public"):
        call_command(
            "remove_orphaned_profile_photos",
            tenant="public",
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    assert _recorded() == {"uploads/users/a.jpg"}
    assert services.calls == []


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


def test_a_rolled_back_upload_is_found_and_a_recorded_photo_has_one_owner(
    storage, settings, tmp_path
):
    """The weekly sweep of unused uploads (``core.unreferenced_files``) and
    the command both see a file whose upload was rolled back. A recorded
    photo is named by its record, so the sweep leaves it to its removal."""
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = _account(image=None)
    with pytest.raises(RuntimeError), transaction.atomic():
        user.image.save("me.jpg", ContentFile(b"photo"))
        raise RuntimeError("later step failed")
    rolled_back = user.image.name
    recorded = storage.save("uploads/users/recorded.jpg", ContentFile(b"old"))
    photo_removal.record_photo_removal(recorded)
    then = (timezone.now() - timedelta(days=2)).timestamp()
    os.utime(storage.path(rolled_back), (then, then))

    assert [file.name for file in survey().unreferenced] == [rolled_back]
    assert photo_removal.orphaned_photos() == [rolled_back]


def test_the_command_fails_for_a_photo_recorded_again_during_its_run(
    services, storage
):
    left = _old_file(storage, "uploads/users/left-behind.jpg")

    def recorded_again(schema_name):
        photo_removal.record_photo_removal(left)
        return True

    with (
        patch(
            "tenant.media_flush.flush_tenant_media", side_effect=recorded_again
        ),
        pytest.raises(CommandError, match="public"),
    ):
        call_command(
            "remove_orphaned_profile_photos",
            tenant="public",
            delete=True,
            stdout=io.StringIO(),
        )

    assert _recorded() == {left}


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
