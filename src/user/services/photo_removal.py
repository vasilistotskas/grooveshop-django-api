"""Remove the profile photos no account shows any more.

Django deletes rows, never their files, so a photo would outlive the account
it belonged to (GDPR erasure), and every photo an account replaced would stay
with nothing naming it, out of that erasure's reach. ``user.signals`` records
each one (:func:`record_photo_removal`) and queues
``user.tasks.remove_profile_photos``; the record goes only once the file is
gone and media-stream and Cloudflare were told to drop their copies, so
whatever fails is tried again, the daily sweep included.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta

from django import db
from django.utils import timezone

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
    return UserAccount._meta.get_field("image").storage


def record_photo_removal(name: str) -> bool:
    """Record that *name* is to be removed; whether it is an account's photo.

    A name outside ``USER_PHOTO_FOLDER`` is a file the store carries, which
    an account merely shows (the demo store's authors).
    """
    if not name.startswith(f"{USER_PHOTO_FOLDER}/"):
        return False
    PhotoRemoval.objects.get_or_create(name=name)
    return True


def _drop_cached_copies(names: Sequence[str]) -> None:
    schema_name = db.connection.schema_name
    media_flush.flush_tenant_media(schema_name)
    # After the flush, never before: see edge.purge_media.
    tenant = Tenant.objects.filter(schema_name=schema_name).first()
    if tenant is not None:
        edge.purge_media(schema_name, edge.file_media_purges(tenant, names))


def remove_recorded_photos() -> dict[str, int]:
    """Remove the recorded photos of the active schema.

    ``stranded`` counts the files that could not be removed: their records
    stay. Raises what the media service or Cloudflare answered when their
    copies could not be dropped; every record then stays.
    """
    storage = _storage()
    removed: list[PhotoRemoval] = []
    shared: list[PhotoRemoval] = []
    stranded = 0
    for removal in PhotoRemoval.objects.order_by("pk"):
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
            stranded += 1
            continue
        removed.append(removal)
    if removed:
        _drop_cached_copies([removal.name for removal in removed])
    PhotoRemoval.objects.filter(
        pk__in=[removal.pk for removal in (*removed, *shared)]
    ).delete()
    return {"removed": len(removed), "stranded": stranded}


def orphaned_photos() -> list[str]:
    """The files of the active schema's photo folder that no account shows:
    left by erasures and replacements made before each was recorded. A folder
    that cannot be read raises."""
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
