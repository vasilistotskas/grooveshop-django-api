"""Remove the profile photos no account shows any more.

Django deletes rows, never their files, so a photo would outlive the account
it belonged to (GDPR erasure), and every photo an account replaced would stay
with nothing naming it, out of that erasure's reach. Each one is recorded
(:func:`record_photo_removal`) in the transaction that drops the reference:
by ``UserAccount.save`` when it is replaced, by ``user.signals`` when the
account goes. ``user.tasks.remove_profile_photos`` removes what is recorded,
at once after an erasure and daily otherwise: each run drops every image the
store has cached, and any customer can change a photo at will.

A record goes only once its file is gone and media-stream and Cloudflare
dropped their copies, so whatever fails is tried again by the next run.
"""

from __future__ import annotations

import errno
import logging
import os
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

from django import db
from django.utils import timezone

from core import retention
from core.cache import edge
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
    # the record before that it is not the one to delete.
    PhotoRemoval.objects.update_or_create(name=name)
    return True


def _drop_cached_copies(names: Sequence[str]) -> list[str]:
    """Drop the copies the caches made of *names*; what could not be told to,
    and may still serve them.

    A cache nobody configured is one the environment does not have
    (``edge.is_configured``). Where Cloudflare is, the media service behind
    it has to be too.
    """
    schema_name = db.connection.schema_name
    tenant = Tenant.objects.filter(schema_name=schema_name).first()
    flushed = media_flush.flush_tenant_media(schema_name)
    if not edge.is_configured(tenant):
        return []
    if tenant is None:
        raise edge.EdgePurgeError(f"No tenant row for {schema_name}")
    # After the flush, never before: see edge.purge_media.
    missed = edge.purge_media_files(tenant, names)
    return missed if flushed else ["the media service", *missed]


def _forget(removals: Sequence[PhotoRemoval]) -> None:
    """Delete the records as this run read them: one written again since (the
    last account showing the photo went meanwhile) is still to be done."""
    for removal in removals:
        retention.delete_in_batches(
            PhotoRemoval.objects.filter(
                pk=removal.pk, updated_at=removal.updated_at
            )
        )


def remove_recorded_photos() -> dict[str, int]:
    """Remove the recorded photos of the active schema.

    ``kept`` counts the records that stay for the next run: their file could
    not be removed, or a host may still serve its copies. Raises what the
    media service or Cloudflare answered when it failed, and when the store's
    media folder is missing: the record of every photo to remove then stays.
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
    _forget(shared)
    if removed and (
        missed := _drop_cached_copies([removal.name for removal in removed])
    ):
        logger.error(
            "Profile photo removals %s are kept for the next run: the files "
            "are gone, but their images could not be purged from %s",
            ", ".join(str(removal.pk) for removal in removed),
            ", ".join(missed),
        )
        return {"removed": 0, "kept": kept + len(removed)}
    _forget(removed)
    return {"removed": len(removed), "kept": kept}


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
