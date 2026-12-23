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
from unittest.mock import patch

import pytest
import requests
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.utils import timezone
from PIL import Image

from core.cache import edge
from core.net.safe_fetch import FetchedResponse
from core.unreferenced_files import survey
from tenant.media_flush import MAX_FILES_PER_FLUSH
from tenant.models import Tenant, TenantDomain
from tenant.storage import TenantFileSystemStorage
from tests.utils.concurrency import in_thread
from tests.utils.profile_photos import (
    FLUSH,
    PURGE,
    account,
    daily_run,
    flushed,
    purged,
    recorded,
    removed,
)
from tests.utils.staff import store_tenant
from user import tasks
from user.models.photo_removal import PhotoRemoval
from user.services import photo_removal
from user.services.gdpr import anonymise_and_delete_user

User = get_user_model()

pytestmark = pytest.mark.django_db


def test_erasure_removes_the_photo_and_every_cached_copy(
    services, storage, committed
):
    user = account()
    name = user.image.name
    assert storage.exists(name)

    with committed():
        anonymise_and_delete_user(user)
        assert storage.exists(name)

    assert not storage.exists(name)
    assert services.calls == removed(name)
    assert not PhotoRemoval.objects.exists()


def test_a_rolled_back_erasure_keeps_the_photo(services, storage, committed):
    user = account()

    with committed(), pytest.raises(RuntimeError), transaction.atomic():
        anonymise_and_delete_user(user)
        raise RuntimeError("later step failed")

    assert storage.exists(user.image.name)
    assert services.calls == []
    assert not PhotoRemoval.objects.exists()


def test_a_photo_uploaded_after_the_account_was_loaded_goes_too(
    services, storage, committed
):
    stale = account()
    first = stale.image.name
    current = User.objects.get(pk=stale.pk)
    with committed():
        current.image.save("new.jpg", ContentFile(b"new"))
    newest = current.image.name

    with committed():
        anonymise_and_delete_user(stale)

    assert not storage.exists(newest)
    assert services.calls == removed(first, newest)


def test_a_file_that_cannot_be_removed_stays_recorded_until_it_can(
    services, storage, committed
):
    user = account()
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

    daily_run()

    assert not storage.exists(name)
    assert services.calls == removed(name)
    assert not PhotoRemoval.objects.exists()


@pytest.mark.parametrize(
    ("unreachable", "error"),
    [(FLUSH, requests.ConnectionError), (PURGE, edge.EdgePurgeError)],
)
def test_the_record_stays_until_the_cached_copies_are_dropped(
    services, storage, committed, unreachable, error
):
    user = account()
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
        removed(name) if unreachable == FLUSH else [purged(name)]
    )
    assert not PhotoRemoval.objects.exists()


def test_the_media_service_is_asked_only_for_what_it_has_not_dropped(
    services, committed
):
    first, second = account(), account()
    services.down.add(PURGE)
    anonymise_and_delete_user(first)
    with pytest.raises(edge.EdgePurgeError):
        photo_removal.remove_recorded_photos()
    with pytest.raises(edge.EdgePurgeError):
        photo_removal.remove_recorded_photos()
    assert services.calls == [flushed(first.image.name)]

    services.down.clear()
    services.calls.clear()
    anonymise_and_delete_user(second)
    photo_removal.remove_recorded_photos()

    assert services.calls == [
        flushed(second.image.name),
        purged(first.image.name, second.image.name),
    ]
    assert recorded() == set()


def _record(count: int) -> list[str]:
    names = [f"uploads/users/{number}.jpg" for number in range(count)]
    for name in names:
        photo_removal.record_photo_removal(name)
    return names


def test_more_photos_than_one_flush_takes_are_flushed_in_several(services):
    names = _record(MAX_FILES_PER_FLUSH + 1)

    counts = photo_removal.remove_recorded_photos()

    assert services.calls == [
        flushed(*names[:MAX_FILES_PER_FLUSH]),
        flushed(names[-1]),
        purged(*names),
    ]
    assert counts == {"removed": len(names), "kept": 0}


def test_a_flush_that_could_not_finish_is_tried_again_without_the_earlier_ones(
    services,
):
    names = _record(MAX_FILES_PER_FLUSH + 1)
    services.statuses[FLUSH] = [200, 503]

    with pytest.raises(Retry):
        daily_run()
    counts = daily_run()

    assert services.calls == [
        flushed(*names[:MAX_FILES_PER_FLUSH]),
        flushed(names[-1]),
        flushed(names[-1]),
        purged(*names),
    ]
    assert counts == {"status": "success", "removed": len(names), "kept": 0}
    assert recorded() == set()


@pytest.mark.parametrize("cloudflare", [True, False])
def test_photos_the_media_service_refuses_are_reported_and_stay_recorded(
    services, settings, caplog, cloudflare
):
    """The same request would be refused again, so the task does not repeat
    it, and the other photos of the run are removed all the same."""
    if not cloudflare:
        _unset(settings, *_CLOUDFLARE)
    names = _record(MAX_FILES_PER_FLUSH + 1)
    refused, dropped = names[:MAX_FILES_PER_FLUSH], names[-1]
    services.statuses[FLUSH] = [400]

    with caplog.at_level(logging.ERROR, "user.services.photo_removal"):
        counts = daily_run()

    assert services.calls == [
        flushed(*refused),
        flushed(dropped),
        *([purged(dropped)] if cloudflare else []),
    ]
    assert counts == {"status": "success", "removed": 1, "kept": len(refused)}
    assert recorded() == set(refused)
    assert not PhotoRemoval.objects.exclude(media_flushed_at=None).exists()
    [error] = [
        entry.getMessage()
        for entry in caplog.records
        if entry.levelno == logging.ERROR
    ]
    first = PhotoRemoval.objects.order_by("pk").first()
    assert f"removals {first.pk}, " in error
    assert "400 Client Error" in error
    assert "uploads/users" not in error


def test_nothing_is_purged_when_the_media_service_refuses_every_photo(services):
    [name] = _record(1)
    services.statuses[FLUSH] = [400]

    counts = photo_removal.remove_recorded_photos()

    assert services.calls == [flushed(name)]
    assert counts == {"removed": 0, "kept": 1}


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

    assert services.calls == removed(name)
    assert recorded() == set()


def test_a_photo_recorded_again_during_the_flush_is_not_marked_flushed(
    services,
):
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)

    def recorded_again(schema_name, names):
        photo_removal.record_photo_removal(name)
        return True

    with patch(
        "tenant.media_flush.flush_media_files", side_effect=recorded_again
    ):
        counts = photo_removal.remove_recorded_photos()

    assert PhotoRemoval.objects.get().media_flushed_at is None
    assert counts == {"removed": 0, "kept": 1}


def test_a_shared_photo_recorded_again_during_the_run_is_counted_as_kept(
    services, storage
):
    shared = account().image.name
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
    assert recorded() == {shared}


def test_replaced_and_cleared_photos_wait_for_the_daily_run(
    services, storage, committed
):
    """A customer can change a photo at will, and Cloudflare takes few purges
    a minute: one a day, however many changed."""
    first, second = account(), account()
    replaced, cleared = first.image.name, second.image.name

    with committed():
        first.image.save("second.png", ContentFile(b"second"))
        second.image = None
        second.save(update_fields=["image"])

    assert services.calls == []
    assert storage.exists(replaced)
    assert recorded() == {replaced, cleared}

    daily_run()

    assert not storage.exists(replaced)
    assert not storage.exists(cleared)
    assert storage.exists(first.image.name)
    assert services.calls == removed(replaced, cleared)
    assert recorded() == set()


def test_erasure_takes_the_photos_the_account_had_replaced_too(
    services, storage, committed
):
    user = account()
    old = user.image.name
    with committed():
        user.image.save("second.png", ContentFile(b"second"))
    newest = user.image.name

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(old)
    assert not storage.exists(newest)
    assert services.calls == removed(old, newest)


def test_saving_something_else_keeps_the_photo(services, storage, committed):
    user = account()

    with committed():
        user.first_name = "Eleni"
        user.save()
        user.save(update_fields=["first_name"])

    assert storage.exists(user.image.name)
    assert services.calls == []


def test_a_photo_another_account_shows_is_kept(services, storage, committed):
    first = account()
    second = account(image=None)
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
    first, last, other = account(), account(image=None), account()
    shared = first.image.name
    User.objects.filter(pk=last.pk).update(image=shared)
    anonymise_and_delete_user(first)
    anonymise_and_delete_user(other)

    def last_account_goes(schema_name, names):
        anonymise_and_delete_user(User.objects.get(pk=last.pk))
        return True

    with patch(
        "tenant.media_flush.flush_media_files", side_effect=last_account_goes
    ):
        photo_removal.remove_recorded_photos()

    assert storage.exists(shared)
    assert recorded() == {shared}

    daily_run()

    assert not storage.exists(shared)
    assert recorded() == set()


@pytest.mark.django_db(transaction=True)
def test_the_run_waits_for_a_photo_being_recorded_again(services, storage):
    first, last = account(), account(image=None)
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
    assert recorded() == {shared}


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
    user = account()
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
    user = account()
    name = user.image.name

    with committed():
        anonymise_and_delete_user(user)

    assert services.calls == []
    assert recorded() == {name}

    settings.MEDIA_STREAM_INTERNAL_SECRET = secret
    daily_run()

    assert services.calls == removed(name)
    assert recorded() == set()


def test_an_own_assets_host_without_a_zone_has_nothing_to_purge(
    services, storage, committed
):
    """The store's host is then not behind our Cloudflare."""
    _own_assets_host("assets.own.example")
    user = account()

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(user.image.name)
    assert services.calls == removed(user.image.name)
    assert recorded() == set()


@pytest.mark.parametrize(
    "unset",
    [_CLOUDFLARE, (*_CLOUDFLARE, "MEDIA_STREAM_INTERNAL_SECRET")],
    ids=["no Cloudflare", "no Cloudflare and no media service"],
)
def test_no_record_stays_where_there_is_no_cloudflare(
    services, storage, committed, settings, unset
):
    _unset(settings, *unset)
    user = account()

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(user.image.name)
    assert recorded() == set()


def test_a_missing_media_folder_is_a_failure_not_an_empty_one(
    services, settings, tmp_path
):
    photo_removal.record_photo_removal("uploads/users/a.jpg")
    settings.MEDIA_ROOT = str(tmp_path / "not-mounted")

    with pytest.raises(FileNotFoundError):
        daily_run()
    with pytest.raises(CommandError, match="public"):
        call_command(
            "remove_orphaned_profile_photos",
            tenant="public",
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    assert recorded() == {"uploads/users/a.jpg"}
    assert services.calls == []


def test_a_file_the_store_carries_is_not_the_accounts_to_remove(
    services, storage, committed
):
    name = storage.save("uploads/demo/portrait.avif", ContentFile(b"demo"))
    user = account(image=None)
    User.objects.filter(pk=user.pk).update(image=name)

    with committed():
        anonymise_and_delete_user(User.objects.get(pk=user.pk))

    assert storage.exists(name)
    assert not PhotoRemoval.objects.exists()


def test_an_avatar_arriving_after_the_erasure_is_not_saved(
    services, storage, committed
):
    """Saving the account read before the download would insert it again."""
    user = account()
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
    User.objects.filter(pk=account(image=None).pk).update(image=shown)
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
    assert services.calls == removed(left)


def test_a_rolled_back_upload_is_found_and_a_recorded_photo_has_one_owner(
    storage, settings, tmp_path
):
    """The weekly sweep of unused uploads (``core.unreferenced_files``) and
    the command both see a file whose upload was rolled back. A recorded
    photo is named by its record, so the sweep leaves it to its removal."""
    settings.MEDIA_ROOT = str(tmp_path / "media")
    user = account(image=None)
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

    def recorded_again(schema_name, names):
        photo_removal.record_photo_removal(left)
        return True

    with (
        patch(
            "tenant.media_flush.flush_media_files", side_effect=recorded_again
        ),
        pytest.raises(CommandError, match="public"),
    ):
        call_command(
            "remove_orphaned_profile_photos",
            tenant="public",
            delete=True,
            stdout=io.StringIO(),
        )

    assert recorded() == {left}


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
