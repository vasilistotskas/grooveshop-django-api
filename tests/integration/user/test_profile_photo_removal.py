"""A profile photo leaves storage with its account and Cloudflare a few
minutes later, and, from the next daily run on, once the account replaced it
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
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from PIL import Image

from core.cache import edge
from core.net.safe_fetch import FetchedResponse
from core.unreferenced_files import survey
from tenant.models import Tenant, TenantDomain
from tenant.storage import TenantFileSystemStorage
from tests.utils.concurrency import in_thread
from tests.utils.profile_photos import (
    PURGE,
    PURGE_DELAY,
    PURGE_RUN_DELAY,
    account,
    daily_run,
    purged,
    recorded,
    run_after,
)
from tests.utils.staff import store_tenant
from user import tasks
from user.models.photo_removal import PhotoRemoval
from user.services import photo_removal
from user.services.gdpr import anonymise_and_delete_user

User = get_user_model()

pytestmark = pytest.mark.django_db


def test_erasure_removes_the_file_at_once_and_its_images_after_the_delay(
    services, storage, committed
):
    """media-stream may hand out a copy for 5 minutes more, which Cloudflare
    would fetch again. The removal is done only once Cloudflare purged."""
    user = account()
    name = user.image.name
    assert storage.exists(name)

    with committed():
        anonymise_and_delete_user(user)
        assert storage.exists(name)

    assert not storage.exists(name)
    assert services.calls == []

    counts = run_after(PURGE_DELAY - timedelta(seconds=10))

    assert counts == {
        "status": "success",
        "removed": 0,
        "waiting": 0,
        "kept": 0,
    }
    assert services.calls == []
    assert recorded() == {name}

    assert run_after(PURGE_DELAY)["removed"] == 1
    assert services.calls == [purged(name)]
    assert recorded() == set()


def _queued_by(run) -> list[float]:
    """The delays, in seconds, of the purges that *run* queues."""
    with patch.object(tasks.purge_profile_photo_images, "apply_async") as queue:
        run()
    return [call.kwargs["countdown"] for call in queue.call_args_list]


def test_the_run_that_removes_a_file_queues_the_one_that_purges(
    services, storage
):
    photo_removal.record_photo_removal("uploads/users/a.jpg")

    assert _queued_by(tasks.remove_recorded_photos) == [
        PURGE_RUN_DELAY.total_seconds()
    ]


def test_a_run_that_failed_after_it_removed_a_file_is_retried_with_the_purge(
    services, storage
):
    """The retry finds the file gone and its record waiting."""
    shown = account()
    photo_removal.record_photo_removal("uploads/users/a.jpg")
    photo_removal.record_photo_removal(shown.image.name)

    with (
        patch.object(photo_removal, "_forget", side_effect=OperationalError),
        patch.object(
            photo_removal, "images_wait", side_effect=OperationalError
        ),
        pytest.raises(OperationalError),
    ):
        tasks.remove_recorded_photos()
    assert PhotoRemoval.objects.filter(purge_from__isnull=False).count() == 1

    assert _queued_by(tasks.remove_recorded_photos) == [
        PURGE_RUN_DELAY.total_seconds()
    ]


def test_the_queued_purge_purges_and_queues_nothing(services, storage):
    photo_removal.record_photo_removal("uploads/users/due.jpg")
    photo_removal.remove_files()
    PhotoRemoval.objects.update(purge_from=timezone.now())
    photo_removal.record_photo_removal("uploads/users/waiting.jpg")
    photo_removal.remove_files()

    assert (
        _queued_by(lambda: tasks.purge_profile_photo_images.apply().get()) == []
    )
    assert services.calls == [purged("uploads/users/due.jpg")]
    assert recorded() == {"uploads/users/waiting.jpg"}


def test_a_due_photo_is_purged_although_no_file_can_be_removed(
    services, storage, settings, tmp_path
):
    photo_removal.record_photo_removal("uploads/users/due.jpg")
    photo_removal.remove_files()
    PhotoRemoval.objects.update(purge_from=timezone.now())
    photo_removal.record_photo_removal("uploads/users/new.jpg")
    settings.MEDIA_ROOT = str(tmp_path / "not-mounted")

    with pytest.raises(FileNotFoundError):
        tasks.remove_recorded_photos()

    assert services.calls == [purged("uploads/users/due.jpg")]
    assert recorded() == {"uploads/users/new.jpg"}


@pytest.mark.parametrize(
    "task", [tasks.remove_profile_photos, tasks.purge_profile_photo_images]
)
def test_a_purge_cloudflare_refuses_is_tried_again_over_minutes(
    services, storage, task
):
    """Five purges a minute for all stores: a retry seconds later meets the
    same limit."""
    photo_removal.record_photo_removal("uploads/users/due.jpg")
    photo_removal.remove_files()
    PhotoRemoval.objects.update(purge_from=timezone.now())
    services.down.add(PURGE)

    # The longest wait each retry can draw (Celery's full jitter).
    with (
        patch("celery.utils.time.random.randrange", lambda stop: stop - 1),
        patch.object(task, "retry", side_effect=Retry) as retry,
    ):
        for attempt in range(task.max_retries):
            with pytest.raises(Retry):
                task.apply(retries=attempt, throw=True)

    assert [call.kwargs["countdown"] for call in retry.call_args_list] == [
        60,
        120,
        240,
        480,
        600,
    ]


def test_a_purge_that_fails_leaves_the_later_run_of_another_photo_queued(
    services, storage
):
    photo_removal.record_photo_removal("uploads/users/due.jpg")
    photo_removal.remove_files()
    PhotoRemoval.objects.update(purge_from=timezone.now())
    photo_removal.record_photo_removal("uploads/users/new.jpg")
    services.down.add(PURGE)

    def run():
        with pytest.raises(edge.EdgePurgeError):
            tasks.remove_recorded_photos()

    assert _queued_by(run) == [PURGE_RUN_DELAY.total_seconds()]
    assert recorded() == {"uploads/users/due.jpg", "uploads/users/new.jpg"}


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
    run_after(PURGE_DELAY)
    assert services.calls == [purged(first, newest)]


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

    run_after(PURGE_DELAY)

    assert services.calls == [purged(name)]
    assert not PhotoRemoval.objects.exists()


def test_the_record_stays_until_cloudflare_answers(services, storage):
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)
    photo_removal.remove_files()
    PhotoRemoval.objects.update(purge_from=timezone.now())
    services.down.add(PURGE)

    with pytest.raises(edge.EdgePurgeError):
        photo_removal.purge_images()

    assert recorded() == {name}

    services.down.clear()
    photo_removal.purge_images()

    assert services.calls == [purged(name)]
    assert recorded() == set()


def test_each_photo_waits_its_own_time(services, storage):
    photo_removal.record_photo_removal("uploads/users/first.jpg")
    daily_run()
    PhotoRemoval.objects.update(purge_from=timezone.now())
    photo_removal.record_photo_removal("uploads/users/second.jpg")

    # The run this one queues is not to purge the first photo for it.
    with patch.object(tasks.purge_profile_photo_images, "apply_async"):
        counts = tasks.remove_recorded_photos()

    assert counts == {"removed": 1, "waiting": 1, "kept": 0}
    assert services.calls == [purged("uploads/users/first.jpg")]
    assert recorded() == {"uploads/users/second.jpg"}


def test_a_photo_recorded_again_waits_again(services, storage):
    """An account may have shown it since, and its images were cached."""
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)
    photo_removal.remove_files()
    assert PhotoRemoval.objects.get().purge_from is not None

    photo_removal.record_photo_removal(name)

    assert PhotoRemoval.objects.get().purge_from is None


def test_a_photo_recorded_again_while_its_file_goes_is_done_again(
    services, storage
):
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)

    with patch.object(
        TenantFileSystemStorage,
        "delete",
        side_effect=photo_removal.record_photo_removal,
    ):
        counts = photo_removal.remove_files()

    assert PhotoRemoval.objects.get().purge_from is None
    assert counts == {"waiting": 0, "kept": 1}


def test_a_photo_recorded_again_during_the_purge_stays(services, storage):
    name = "uploads/users/a.jpg"
    photo_removal.record_photo_removal(name)
    photo_removal.remove_files()
    PhotoRemoval.objects.update(purge_from=timezone.now())

    def recorded_again(tenant, names):
        photo_removal.record_photo_removal(name)
        return []

    with patch("core.cache.edge.purge_media_files", side_effect=recorded_again):
        counts = photo_removal.purge_images()

    assert counts == {"removed": 0, "kept": 1}
    assert recorded() == {name}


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
        counts = photo_removal.remove_files()

    assert counts == {"waiting": 1, "kept": 1}
    assert recorded() == {shared, other}


def test_replaced_and_cleared_photos_wait_for_the_daily_run(
    services, storage, committed
):
    """A customer can change a photo at will, and Cloudflare takes a few
    purges a minute for all stores: one a day, however many changed."""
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
    run_after(PURGE_DELAY)
    assert services.calls == [purged(replaced, cleared)]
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
    run_after(PURGE_DELAY)
    assert services.calls == [purged(old, newest)]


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

    # The shared record is read and set aside before the other file goes.
    def last_account_goes(name):
        anonymise_and_delete_user(User.objects.get(pk=last.pk))

    with (
        patch.object(tasks.remove_profile_photos, "apply_async"),
        patch.object(
            TenantFileSystemStorage, "delete", side_effect=last_account_goes
        ),
    ):
        photo_removal.remove_files()

    assert storage.exists(shared)
    assert PhotoRemoval.objects.get(name=shared).purge_from is None

    daily_run()

    assert not storage.exists(shared)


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
        run = in_thread(photo_removal.remove_files, failures)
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

    with committed():
        anonymise_and_delete_user(user)
    assert not storage.exists(name)
    with caplog.at_level(logging.ERROR, "user.services.photo_removal"):
        assert run_after(PURGE_DELAY)["kept"] == 1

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


def test_an_own_assets_host_without_a_zone_has_nothing_to_purge(
    services, storage, committed
):
    """The store's host is then not behind our Cloudflare."""
    _own_assets_host("assets.own.example")
    user = account()

    with committed():
        anonymise_and_delete_user(user)

    assert not storage.exists(user.image.name)
    run_after(PURGE_DELAY)
    assert services.calls == [purged(user.image.name)]
    assert recorded() == set()


def test_nothing_waits_where_there_is_no_cloudflare(
    services, storage, settings
):
    _unset(settings, *_CLOUDFLARE)
    name = storage.save("uploads/users/a.jpg", ContentFile(b"photo"))
    photo_removal.record_photo_removal(name)

    assert _queued_by(tasks.remove_recorded_photos) == []
    assert not storage.exists(name)
    assert recorded() == set()
    assert services.calls == []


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

    out = io.StringIO()
    queued = _queued_by(
        lambda: call_command(
            "remove_orphaned_profile_photos",
            tenant="public",
            delete=True,
            stdout=out,
        )
    )

    assert "1 file(s) gone; a task purges their images" in out.getvalue()
    assert queued == [PURGE_RUN_DELAY.total_seconds()]
    assert not storage.exists(left)
    assert storage.exists(shown)
    assert storage.exists(fresh)
    run_after(PURGE_DELAY)
    assert services.calls == [purged(left)]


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
    services, storage, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    left = _old_file(storage, "uploads/users/left-behind.jpg")

    with (
        patch.object(
            TenantFileSystemStorage,
            "delete",
            side_effect=photo_removal.record_photo_removal,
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
