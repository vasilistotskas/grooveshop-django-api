"""The life of a ``CatalogueJob``: asked for, written, downloaded, deleted.

The row decides whether there is work, when its task starts (``claim``), after
every chunk (``_progress``) and before the file is stored (``_store``), so a
job the nightly sweep gave up on is never finished by a worker that was only
slow, and a task delivered twice stores one file.
"""

from __future__ import annotations

import hashlib
import logging
import tempfile
from collections.abc import Iterator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.files import File
from django.core.files.storage import FileSystemStorage
from django.db import transaction
from django.db.models import Q
from django.utils import timezone, translation

from product.catalogue.columns import columns
from product.catalogue.files import WRITERS
from product.catalogue.rows import Row, Shared, rows
from product.enum.catalogue import (
    CatalogueFileFormat,
    CatalogueJobError,
    CatalogueJobKind,
    CatalogueJobStatus,
)
from product.models.catalogue_job import CatalogueJob, catalogue_file_name
from tenant.storage import ensure_mounted

logger = logging.getLogger(__name__)

FILE_TTL = timedelta(days=7)

#: Every chunk touches the row, and Celery kills a worker at the hard time
#: limit, so an unfinished job not touched for twice that is dead.
STUCK_AFTER = timedelta(seconds=2 * settings.CELERY_TASK_TIME_LIMIT)


class GivenUp(Exception):
    """The job was marked failed, or finished by another copy of its task,
    while this one was writing."""


def request_export(
    user: Any,
    product_ids: Sequence[int],
    *,
    file_format: CatalogueFileFormat,
    with_cost_price: bool,
    language: str,
) -> CatalogueJob:
    """A new export for the staff member *user*, whose task the caller
    queues."""
    return CatalogueJob.objects.create(
        kind=CatalogueJobKind.EXPORT,
        file_format=file_format,
        with_cost_price=with_cost_price,
        language=language,
        product_ids=list(product_ids),
        requested_by=user,
    )


def claim(job_id: int, *, retrying: bool) -> CatalogueJob | None:
    """The job its task has to work on, or one that is READY when only its
    email is left; ``None`` when there is nothing to do. A *retrying* task
    takes up the job its own last attempt marked FAILED, never one the sweep
    gave up on."""
    claimable = Q(
        status__in=(CatalogueJobStatus.PENDING, CatalogueJobStatus.RUNNING)
    )
    if retrying:
        claimable |= Q(
            status=CatalogueJobStatus.FAILED,
            error_code=CatalogueJobError.FAILED,
        )
    CatalogueJob.objects.filter(claimable, pk=job_id).update(
        status=CatalogueJobStatus.RUNNING,
        done=0,
        error_code="",
        updated_at=timezone.now(),
    )
    return CatalogueJob.objects.filter(
        pk=job_id,
        status__in=(CatalogueJobStatus.RUNNING, CatalogueJobStatus.READY),
    ).first()


def _progress(job: CatalogueJob, done: int) -> None:
    kept = CatalogueJob.objects.filter(
        pk=job.pk, status=CatalogueJobStatus.RUNNING
    ).update(done=done, updated_at=timezone.now())
    if not kept:
        raise GivenUp
    job.done = done


def _counted(
    job: CatalogueJob, chunks: Iterator[list[Row]]
) -> Iterator[list[Row]]:
    """*chunks*, each counted on *job* once it is written."""
    done = 0
    for chunk in chunks:
        yield chunk
        done += len(chunk)
        _progress(job, done)


def write_export(job: CatalogueJob) -> CatalogueJob:
    """Write the file of *job* and mark it READY."""
    with (
        tempfile.TemporaryDirectory() as folder,
        translation.override(job.language),
    ):
        path = Path(folder) / "catalogue"
        shared = Shared.load()
        texts_left_out = WRITERS[CatalogueFileFormat(job.file_format)](
            path,
            columns(with_cost_price=job.with_cost_price),
            _counted(job, rows(job.product_ids, shared)),
            shared,
        )
        return _store(job.pk, path, job.done, texts_left_out)


@transaction.atomic
def _store(
    job_id: int, path: Path, done: int, texts_left_out: int
) -> CatalogueJob:
    """Move the file at *path* to the store's private folder and mark the job
    READY, both under the row's lock, which ``_remove_file``'s callers take
    too: no file is written that its row does not name. *done* is how many
    products this file has: another copy of the task may have started the
    row's own count again."""
    job = (
        CatalogueJob.objects.select_for_update()
        .filter(pk=job_id, status=CatalogueJobStatus.RUNNING)
        .first()
    )
    if job is None:
        raise GivenUp
    # What a worker that died here before left behind: storage would give
    # this file another name beside it.
    _remove_file(job)
    with path.open("rb") as file:
        job.sha256 = hashlib.file_digest(file, "sha256").hexdigest()
        file.seek(0)
        job.file.save(path.name, File(file), save=False)
    job.done = done
    job.file_size = path.stat().st_size
    job.texts_left_out = texts_left_out
    job.status = CatalogueJobStatus.READY
    job.expires_at = timezone.now() + FILE_TTL
    job.save()
    return job


def _remove_file(job: CatalogueJob) -> None:
    """Delete what *job* has on disk, if anything. Raises ``OSError`` when
    it cannot."""
    job.file.storage.delete(catalogue_file_name(job))


def _end(job: CatalogueJob, status: CatalogueJobStatus, error: str) -> bool:
    """Delete the file of *job* (its row locked by the caller) and mark it
    *status*. Returns ``False``, the row left as it is, when the file cannot
    be deleted: the next sweep tries again."""
    try:
        if job.file:
            # On a volume that is away, deleting it would pass as done.
            storage = CatalogueJob.file.field.storage
            assert isinstance(storage, FileSystemStorage)
            ensure_mounted(storage)
        _remove_file(job)
    except OSError:
        logger.exception(
            "Could not delete the file of catalogue job %s; leaving the row "
            "as it is for the next run",
            job.pk,
        )
        return False
    job.file = ""
    job.status = status
    job.error_code = error
    job.save(update_fields=["file", "status", "error_code", "updated_at"])
    return True


@transaction.atomic
def fail(job_id: int) -> None:
    """Mark an unfinished job FAILED. Nothing to do when another copy of its
    task finished it."""
    job = (
        CatalogueJob.objects.all()
        .unfinished()
        .select_for_update()
        .filter(pk=job_id)
        .first()
    )
    if job is not None:
        _end(job, CatalogueJobStatus.FAILED, CatalogueJobError.FAILED)


@transaction.atomic
def sweep() -> dict[str, int]:
    """Delete the files past their expiry, keeping their rows, and fail the
    jobs whose worker died."""
    expired = [
        _end(job, CatalogueJobStatus.EXPIRED, "")
        for job in CatalogueJob.objects.all()
        .past_expiry()
        .select_for_update(skip_locked=True)
    ]
    failed = [
        _end(job, CatalogueJobStatus.FAILED, CatalogueJobError.TIMED_OUT)
        for job in CatalogueJob.objects.all()
        .stuck(timezone.now() - STUCK_AFTER)
        .select_for_update(skip_locked=True)
    ]
    return {
        "expired": expired.count(True),
        "failed": failed.count(True),
        "stranded": expired.count(False) + failed.count(False),
    }
