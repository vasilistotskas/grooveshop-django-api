"""What goes when an import's week is over: its file, its report and its
rows."""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from product.enum.catalogue import CatalogueJobStatus, CatalogueNameState
from product.models.catalogue_import import (
    CatalogueImport,
    CatalogueImportRow,
    catalogue_report_name,
)
from product.models.catalogue_job import CatalogueJob, catalogue_file_name

logger = logging.getLogger(__name__)


def purge() -> dict[str, int]:
    """Delete the files and the rows of imports past their week. The job and
    its counts stay."""
    purged = stranded = 0
    for this in list(
        CatalogueImport.objects.filter(
            is_busy=False, job__expires_at__lt=timezone.now()
        ).filter(
            # An undo has no file, and is over with its rows.
            ~Q(job__file="")
            | Q(undoes__isnull=False)
            & (
                Exists(
                    CatalogueImportRow.objects.filter(
                        catalogue_import=OuterRef("pk")
                    )
                )
                | Q(job__status=CatalogueJobStatus.REVIEW)
            )
        )
    ):
        try:
            purged += _purge(this.pk)
        except OSError:
            logger.exception(
                "Could not delete the files of catalogue import %s; leaving "
                "it as it is for the next run",
                this.job_id,
            )
            stranded += 1
    return {"purged": purged, "stranded": stranded}


@transaction.atomic
def _purge(import_id: int) -> bool:
    """Purge one import, unless it was applied since it was chosen, which
    keeps it for another week, or an undo of it is at work. ``start_applying``
    waits for the same lock."""
    this = (
        CatalogueImport.objects.select_for_update()
        .filter(pk=import_id, is_busy=False)
        .first()
    )
    if (
        this is None
        or this.job.is_within_expiry
        or CatalogueImport.objects.filter(undoes=this, is_busy=True).exists()
    ):
        return False
    if not this.is_undo:
        if not this.job.file:
            return False
        this.job.file.storage.delete(catalogue_file_name(this.job))
        this.report.storage.delete(catalogue_report_name(this))
    this.rows.all().delete()
    # What it made stays on record.
    this.names.filter(state=CatalogueNameState.WAITING).delete()
    CatalogueImport.objects.filter(pk=this.pk).update(report="")
    CatalogueJob.objects.filter(
        pk=this.job_id,
        status__in=(CatalogueJobStatus.REVIEW, CatalogueJobStatus.ASKING),
    ).update(status=CatalogueJobStatus.EXPIRED)
    CatalogueJob.objects.filter(pk=this.job_id).update(file="")
    return True
