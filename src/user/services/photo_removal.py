"""Remove the profile photos no account shows any more.

Django deletes rows, never their files, so a photo would outlive the account
it belonged to (GDPR erasure), and every photo an account replaced would stay
with nothing naming it, out of that erasure's reach. Each one is recorded
(:func:`record_photo_removal`) in the transaction that drops the reference:
by ``UserAccount.save`` when it is replaced, by ``user.signals`` when the
account goes. ``user.tasks.remove_profile_photos`` removes what is recorded,
at once after an erasure and daily otherwise: each run is a Cloudflare purge,
of which an account has few a minute (``core.cache.edge``), and any customer
can change a photo at will.

A record goes only once its file is gone and media-stream and Cloudflare
dropped their copies, so whatever fails is tried again by the next run. What
media-stream dropped is kept on the record (``media_flushed_at``): a run that
only has Cloudflare left does not ask media-stream again.
"""

from __future__ import annotations

import errno
import logging
import os
from collections.abc import Sequence
from datetime import timedelta
from itertools import batched
from pathlib import Path

import requests
from django import db
from django.db.models import QuerySet
from django.utils import timezone

from core import retention
from core.cache import edge
from core.retry import is_permanent_http_failure
from tenant import media_flush
from tenant.models import Tenant
from user.models.account import USER_PHOTO_FOLDER, UserAccount
from user.models.photo_removal import PhotoRemoval

logger = logging.getLogger(__name__)

#: A file younger than this may belong to a request still saving its account:
#: the file is written before the row that names it commits.
_UPLOAD_GRACE = timedelta(hours=1)


def _storage():
    """Where the active store keeps its photos.

    Raises without its media folder: a volume that is not mounted would
    otherwise read as a store whose files are all gone.
    """
    storage = UserAccount._meta.get_field("image").storage
    if not Path(storage.location).is_dir():
        raise FileNotFoundError(
            errno.ENOENT, os.strerror(errno.ENOENT), storage.location
        )
    return storage


def record_photo_removal(name: str) -> bool:
    """Record that *name* is to be removed; whether it is an account's photo.

    A name outside ``USER_PHOTO_FOLDER`` is a file the store carries, which
    an account merely shows (the demo store's authors).
    """
    if not name.startswith(f"{USER_PHOTO_FOLDER}/"):
        return False
    # A photo recorded again moves ``updated_at``, which tells a run that read
    # the record before that it is not the one to delete. It may have been
    # shown, and cached, since the flush.
    PhotoRemoval.objects.update_or_create(
        name=name, defaults={"media_flushed_at": None}
    )
    return True


def _as_read(removal: PhotoRemoval) -> QuerySet[PhotoRemoval]:
    """The record as this run read it: nothing when it was written again
    since (the last account showing the photo went meanwhile), as it is then
    still to be done."""
    return PhotoRemoval.objects.filter(
        pk=removal.pk, updated_at=removal.updated_at
    )


def _ids(removals: Sequence[PhotoRemoval]) -> str:
    """The records as a log names them: a photo's name can hold a person's."""
    return ", ".join(str(removal.pk) for removal in removals)


def _flush_media_service(
    schema_name: str, removals: Sequence[PhotoRemoval]
) -> tuple[bool, list[PhotoRemoval]]:
    """Have media-stream drop its copies of *removals*, whose files are gone,
    but those it dropped for an earlier run.

    Whether there is a media service to ask, and the removals it refused.
    Raises when it could not be reached or could not finish (503): the whole
    run is then tried again, without what it had dropped by then.
    """
    waiting = [
        removal for removal in removals if removal.media_flushed_at is None
    ]
    refused: list[PhotoRemoval] = []
    for batch in batched(waiting, media_flush.MAX_FILES_PER_FLUSH):
        try:
            if not media_flush.flush_media_files(
                schema_name, [removal.name for removal in batch]
            ):
                return False, []
        except requests.HTTPError as exc:
            if not is_permanent_http_failure(exc):
                raise
            # The same request gets the same answer, so it is not retried, and
            # it says nothing about the other batches.
            logger.error(
                "The media service refused to drop its copies of profile "
                "photo removals %s, which are kept: %s",
                _ids(batch),
                exc,
            )
            refused.extend(batch)
            continue
        # At once, before the step that may fail. ``update`` leaves
        # ``updated_at``, by which the record is still the one read.
        flushed_at = timezone.now()
        for removal in batch:
            _as_read(removal).update(media_flushed_at=flushed_at)
    return True, refused


def _drop_cached_copies(
    removals: Sequence[PhotoRemoval],
) -> tuple[list[PhotoRemoval], list[str]]:
    """Drop the copies the caches made of *removals*: the removals
    media-stream refused, which are not purged from Cloudflare either, and
    what could not be told to drop the others, and may still serve them.

    A cache nobody configured is one the environment does not have
    (``edge.is_configured``). Where Cloudflare is, the media service behind
    it has to be too, and Cloudflare is purged only once that one dropped its
    copies: the edge would fetch them again (``edge.purge_media``).
    """
    schema_name = db.connection.schema_name
    tenant = Tenant.objects.filter(schema_name=schema_name).first()
    asked, refused = _flush_media_service(schema_name, removals)
    flushed = [removal for removal in removals if removal not in refused]
    if not flushed or not edge.is_configured(tenant):
        return refused, []
    if tenant is None:
        raise edge.EdgePurgeError(f"No tenant row for {schema_name}")
    if not asked:
        return refused, ["the media service"]
    return refused, edge.purge_media_files(
        tenant, [removal.name for removal in flushed]
    )


def _forget(removals: Sequence[PhotoRemoval]) -> int:
    """Delete the records, but one written again since it was read; how many
    stay for that reason."""
    for removal in removals:
        retention.delete_in_batches(_as_read(removal))
    return PhotoRemoval.objects.filter(
        pk__in=[removal.pk for removal in removals]
    ).count()


def remove_recorded_photos() -> dict[str, int]:
    """Remove the recorded photos of the active schema.

    ``kept`` counts the records that stay for the next run: their file could
    not be removed, the media service refused it, a host may still serve its
    copies, or the photo was recorded again while this run worked. Raises
    what the media service or Cloudflare answered when it failed, and when
    the store's media folder is missing: the record of every photo to remove
    then stays.
    """
    recorded = list(PhotoRemoval.objects.order_by("pk"))
    if not recorded:
        return {"removed": 0, "kept": 0}
    storage = _storage()
    removed: list[PhotoRemoval] = []
    shared: list[PhotoRemoval] = []
    kept = 0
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
            kept += 1
            continue
        removed.append(removal)
    kept += _forget(shared)
    if removed:
        refused, missed = _drop_cached_copies(removed)
        kept += len(refused)
        removed = [removal for removal in removed if removal not in refused]
        if missed:
            logger.error(
                "Profile photo removals %s are kept for the next run: the "
                "files are gone, but their images could not be purged from %s",
                _ids(removed),
                ", ".join(missed),
            )
            return {"removed": 0, "kept": kept + len(removed)}
    rewritten = _forget(removed)
    return {"removed": len(removed) - rewritten, "kept": kept + rewritten}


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
