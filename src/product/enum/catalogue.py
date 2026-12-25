from django.db import models
from django.utils.translation import gettext_lazy as _


class CatalogueJobKind(models.TextChoices):
    EXPORT = "EXPORT", _("Export")
    IMPORT = "IMPORT", _("Import")


class CatalogueJobStatus(models.TextChoices):
    PENDING = "PENDING", _("Waiting to start")
    RUNNING = "RUNNING", _("In progress")
    READY = "READY", _("Ready")
    FAILED = "FAILED", _("Failed")
    EXPIRED = "EXPIRED", _("Expired")


class CatalogueFileFormat(models.TextChoices):
    XLSX = "XLSX", _("Excel (XLSX)")
    CSV = "CSV", _("CSV")


class CatalogueJobError(models.TextChoices):
    """Why a job failed, as its page says it."""

    FAILED = "FAILED", _("Something went wrong while the file was written.")
    TIMED_OUT = "TIMED_OUT", _("The work stopped before it was finished.")
