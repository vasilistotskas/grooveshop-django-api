from __future__ import annotations

from datetime import datetime

from django.conf import settings
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from core.models import TimeStampMixinModel, UUIDModel


class UserDataExportQuerySet(models.QuerySet):
    """Queries over the lifecycle of ``UserDataExport`` rows."""

    def unfinished(self):
        """Exports whose bundle is still to be written."""
        return self.filter(
            status__in=(
                UserDataExport.Status.PENDING,
                UserDataExport.Status.PROCESSING,
            )
        )

    def stuck(self, before: datetime):
        """Unfinished exports not touched since *before*."""
        return self.unfinished().filter(updated_at__lt=before)

    def in_flight(self, since: datetime):
        """Unfinished exports touched at or after *since*."""
        return self.unfinished().filter(updated_at__gte=since)


class UserDataExportManager(
    models.Manager["UserDataExport", UserDataExportQuerySet]
):
    _queryset_class = UserDataExportQuerySet

    def unfinished(self) -> UserDataExportQuerySet:
        return self.get_queryset().unfinished()

    def stuck(self, before: datetime) -> UserDataExportQuerySet:
        return self.get_queryset().stuck(before)

    def in_flight(self, since: datetime) -> UserDataExportQuerySet:
        return self.get_queryset().in_flight(since)


class UserDataExport(UUIDModel, TimeStampMixinModel):
    """Tracks async generation of a user's GDPR data-export bundle.

    The actual payload (a single JSON file) is written to private media
    storage by ``export_user_data_task`` and reaches only its owner, signed
    in (``UserAccountViewSet.download_data_export``).
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        PROCESSING = "processing", _("Processing")
        READY = "ready", _("Ready")
        FAILED = "failed", _("Failed")
        EXPIRED = "expired", _("Expired")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="data_exports",
        verbose_name=_("User"),
    )
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    file_path = models.CharField(
        _("File Path"),
        max_length=512,
        blank=True,
        default="",
        help_text=_("Path under MEDIA_ROOT/_private/exports/."),
    )
    file_size = models.PositiveIntegerField(
        _("File Size (bytes)"),
        null=True,
        blank=True,
    )
    expires_at = models.DateTimeField(
        _("Expires At"),
        null=True,
        blank=True,
        help_text=_("When the export can no longer be downloaded."),
    )
    error_message = models.TextField(
        _("Error Message"),
        blank=True,
        default="",
    )

    objects: UserDataExportManager = UserDataExportManager()

    class Meta:
        verbose_name = _("User Data Export")
        verbose_name_plural = _("User Data Exports")
        ordering = ["-created_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(fields=["user", "status"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self) -> str:
        return gettext("Data export #%(id)s for user %(user)s (%(status)s)") % {
            "id": self.pk,
            "user": self.user_id,
            "status": self.get_status_display(),
        }

    @property
    def is_ready(self) -> bool:
        return self.status == self.Status.READY and bool(self.file_path)
