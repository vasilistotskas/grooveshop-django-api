"""What each thing an import writes, a name or a row, does first in its own
transaction."""

from __future__ import annotations

from celery.exceptions import SoftTimeLimitExceeded
from django import db
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from core.retry import TRANSIENT_ERRORS
from product.enum.catalogue import CatalogueJobStatus
from product.models.catalogue_import import CatalogueImport
from product.models.catalogue_job import CatalogueJob

#: How long one waits for what another transaction holds. The connection has
#: no limit but a statement's, which is as long as ten rows.
LOCK_WAIT_MS = 3000

#: What is not about the one name or row, and stops the chunk.
NOT_ABOUT_ONE = (SoftTimeLimitExceeded, MemoryError, *TRANSIENT_ERRORS)


def goes_on(this: CatalogueImport) -> bool:
    """Whether the import is still to be applied, held true until the
    transaction ends: who stops it waits for what is being written, and
    nothing starts after."""
    return (
        CatalogueJob.objects.select_for_update(no_key=True)
        .filter(pk=this.job_id, status=CatalogueJobStatus.APPLYING)
        .exists()
    )


def touch(this: CatalogueImport) -> bool:
    """Say that the import moved, if it still goes on; returns whether."""
    moved = bool(
        CatalogueJob.objects.filter(
            pk=this.job_id, status=CatalogueJobStatus.APPLYING
        ).update(updated_at=timezone.now())
    )
    if moved:
        CatalogueImport.objects.filter(pk=this.pk).update(resumed=0)
    return moved


def limit_waits() -> None:
    """Wait no longer than ``LOCK_WAIT_MS`` for a lock in this transaction."""
    with db.connection.cursor() as cursor:
        cursor.execute(f"SET LOCAL lock_timeout = {LOCK_WAIT_MS}")


def waited_too_long(error: db.OperationalError) -> bool:
    return isinstance(error.__cause__, LockNotAvailable)
