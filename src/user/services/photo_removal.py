"""Remove the profile photos no account shows any more.

Django deletes rows, never their files, so a photo would outlive the account
it belonged to (GDPR erasure), and every photo an account replaced would stay
with nothing naming it, out of that erasure's reach. Each one is recorded
(:func:`record_photo_removal`) in the transaction that drops the reference:
by ``UserAccount.save`` when it is replaced, by ``user.signals`` when the
account goes. ``user.tasks.remove_profile_photos`` removes what is recorded,
at once after an erasure and daily otherwise: a removal ends in a Cloudflare
purge, of which an account has few a minute (``core.cache.edge``), and any
customer can change a photo at will.

It takes two steps. The file goes at once. media-stream may hand out a copy it
made before for a while longer, and Cloudflare would fetch that one again, so
Cloudflare is purged only ``PURGE_DELAY`` later: the record says from when
(``purge_from``). A run that leaves such a record queues the one that purges
(``user.tasks.purge_profile_photo_images``), and the daily run takes up whatever
is left. A record goes, and a photo counts as
removed, only once Cloudflare dropped it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta

from django import db
from django.core.files.storage import FileSystemStorage
from django.db.models import QuerySet
from django.utils import timezone

from core import retention
from core.cache import edge
from tenant.models import Tenant
from tenant.storage import ensure_mounted
from user.models.account import USER_PHOTO_FOLDER, UserAccount
from user.models.photo_removal import PhotoRemoval

logger = logging.getLogger(__name__)

#: A file younger than this may belong to a request still saving its account:
#: the file is written before the row that names it commits.
_UPLOAD_GRACE = timedelta(hours=1)

#: How long after it asked for the original media-stream may still hand out a
#: copy of a profile photo: ``PROFILE_PHOTO_LIFETIME_MS`` in its
#: ``src/MediaStream/common/constants/profile-photo.constant.ts``, which it
#: enforces on every answer. Raise it here first, there only once this runs in
#: production.
_MEDIA_COPY_LIFETIME = timedelta(minutes=5)

#: The two services compare their own clocks, which agree to within seconds,
#: and an answer already on its way has to have reached Cloudflare.
_CLOCK_MARGIN = timedelta(minutes=5)

#: How long after its file went a photo's images may be purged from Cloudflare.
PURGE_DELAY = _MEDIA_COPY_LIFETIME + _CLOCK_MARGIN

#: When the run that purges is queued for: a little later, since a worker's
#: timer does not follow a correction of the clock ``purge_from`` is read by. A
#: run that came a moment early would leave the photo to the daily one.
PURGE_RUN_DELAY = PURGE_DELAY + timedelta(seconds=30)


def _storage():
    """Where the active store keeps its photos.

    Raises without its media folder: a volume that is not mounted would
    otherwise read as a store whose files are all gone.
    """
    storage = UserAccount.image.field.storage
    assert isinstance(storage, FileSystemStorage)
    ensure_mounted(storage)
    return storage


def record_photo_removal(name: str) -> bool:
    """Record that *name* is to be removed; whether it is an account's photo.

    A name outside ``USER_PHOTO_FOLDER`` is a file the store carries, which
    an account merely shows (the demo store's authors).
    """
    if not name.startswith(f"{USER_PHOTO_FOLDER}/"):
        return False
    # A photo recorded again moves ``updated_at``, which tells a run that read
    # the record before that it is not the one to delete. The photo may have
    # been shown, and cached, since its file was last seen gone.
    PhotoRemoval.objects.update_or_create(
        name=name, defaults={"purge_from": None}
    )
    return True


def _as_read(removal: PhotoRemoval) -> QuerySet[PhotoRemoval]:
    """The record as this run read it: nothing when it was written again
    since (the last account showing the photo went meanwhile), as it is then
    still to be done."""
    return PhotoRemoval.objects.filter(
        pk=removal.pk, updated_at=removal.updated_at
    )


def _forget(removals: Sequence[PhotoRemoval]) -> int:
    """Delete the records, but one written again since it was read; how many
    stay for that reason."""
    for removal in removals:
        retention.delete_in_batches(_as_read(removal))
    return PhotoRemoval.objects.filter(
        pk__in=[removal.pk for removal in removals]
    ).count()


def _tenant() -> Tenant | None:
    return Tenant.objects.filter(schema_name=db.connection.schema_name).first()


def remove_files() -> dict[str, int]:
    """Delete the files of the recorded photos of the active schema.

    ``waiting`` counts the files that went and whose images may be purged from
    ``PURGE_DELAY`` on. ``kept`` counts the records the next run takes up
    again: the file could not be removed, or the photo was recorded again
    meanwhile. Raises when the store's media folder is missing.

    A Cloudflare nobody configured is one the environment does not have
    (``edge.is_configured``): nothing has to be waited for.
    """
    counts = {"waiting": 0, "kept": 0}
    recorded = list(PhotoRemoval.objects.filter(purge_from=None).order_by("pk"))
    if not recorded:
        return counts
    storage = _storage()
    behind_edge = edge.is_configured(_tenant())
    shared: list[PhotoRemoval] = []
    for removal in recorded:
        if UserAccount.objects.filter(image=removal.name).exists():
            shared.append(removal)
            continue
        try:
            storage.delete(removal.name)
        except OSError as exc:
            # Never the exception itself: its path can hold a person's name.
            logger.error(
                "Could not remove the file of profile photo removal %s (%s); "
                "it is kept for the next run",
                removal.pk,
                exc.strerror,
            )
            counts["kept"] += 1
            continue
        purge_from = timezone.now()
        if behind_edge:
            purge_from += PURGE_DELAY
        # ``update`` leaves ``updated_at``, by which the record is still the
        # one read.
        if not _as_read(removal).update(purge_from=purge_from):
            counts["kept"] += 1
        elif behind_edge:
            counts["waiting"] += 1
    counts["kept"] += _forget(shared)
    return counts


def images_wait() -> bool:
    """Whether a photo whose file is gone still waits for its purge."""
    return PhotoRemoval.objects.filter(purge_from__gt=timezone.now()).exists()


def purge_images() -> dict[str, int]:
    """Purge from Cloudflare the images of the photos whose time has come,
    and drop their records.

    ``kept`` counts the records that stay for the next run: a host may still
    serve its copies, or the photo was recorded again meanwhile. Raises what
    Cloudflare answered when it failed: every record then stays.
    """
    due = list(
        PhotoRemoval.objects.filter(purge_from__lte=timezone.now()).order_by(
            "pk"
        )
    )
    if not due:
        return {"removed": 0, "kept": 0}
    tenant = _tenant()
    if edge.is_configured(tenant):
        if tenant is None:
            raise edge.EdgePurgeError(
                f"No tenant row for {db.connection.schema_name}"
            )
        missed = edge.purge_media_files(
            tenant, [removal.name for removal in due]
        )
        if missed:
            logger.error(
                "Profile photo removals %s are kept for the next run: the "
                "files are gone, but their images could not be purged from %s",
                ", ".join(str(removal.pk) for removal in due),
                ", ".join(missed),
            )
            return {"removed": 0, "kept": len(due)}
    rewritten = _forget(due)
    return {"removed": len(due) - rewritten, "kept": rewritten}


def orphaned_photos() -> list[str]:
    """The files of the active schema's photo folder that no account shows:
    left by erasures and replacements made before each was recorded. A folder
    that cannot be read raises, and so does a store without its media
    folder."""
    storage = _storage()
    try:
        _folders, files = storage.listdir(USER_PHOTO_FOLDER)
    except FileNotFoundError:
        return []
    shown = set(UserAccount.objects.values_list("image", flat=True))
    written_before = timezone.now() - _UPLOAD_GRACE
    return sorted(
        name
        for name in (f"{USER_PHOTO_FOLDER}/{file}" for file in files)
        if name not in shown
        and storage.get_modified_time(name) <= written_before
    )
