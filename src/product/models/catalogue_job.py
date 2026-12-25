from __future__ import annotations

from datetime import datetime
from typing import Any, Self

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from core.models import TimeStampMixinModel, UUIDModel
from product.enum.catalogue import (
    CatalogueFileFormat,
    CatalogueJobError,
    CatalogueJobKind,
    CatalogueJobStatus,
)
from tenant.staff_actors import StaffActor
from tenant.storage import TenantPrivateFileSystemStorage
lazy from product.models.catalogue_import import CatalogueImport

#: Uploading a file, seeing what it would change, and applying it.
IMPORT_PERMISSION = "product.import_catalogue"


def _private_storage() -> Any:
    """The store's private storage. A callable, so that a migration names
    neither the class nor a location."""
    return TenantPrivateFileSystemStorage()


def catalogue_file_name(job: CatalogueJob, filename: str = "") -> str:
    """Where *job*'s file is, under the store's private folder. Known from
    the row alone, so a file whose worker died before saving the row is still
    found."""
    return f"catalogue/{job.uuid}.{job.file_format.lower()}"


class CatalogueJobQuerySet(models.QuerySet):
    def unfinished(self) -> Self:
        return self.filter(
            status__in=(CatalogueJobStatus.PENDING, CatalogueJobStatus.RUNNING)
        )

    def stuck(self, before: datetime) -> Self:
        """Unfinished exports not touched since *before*."""
        return self.unfinished().filter(
            kind=CatalogueJobKind.EXPORT, updated_at__lt=before
        )

    def past_expiry(self) -> Self:
        """Jobs whose file is still to be deleted."""
        return self.filter(
            status=CatalogueJobStatus.READY, expires_at__lt=timezone.now()
        )


class CatalogueJob(UUIDModel, TimeStampMixinModel):
    """One file of the store's catalogue, written in the background.

    ``product.catalogue.jobs`` writes an export's, ``product.catalogue.imports``
    an import's, whose own state is its ``CatalogueImport``.
    ``docs/catalogue-files.md``.
    """

    kind = models.CharField(
        _("Kind"), max_length=16, choices=CatalogueJobKind.choices
    )
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=CatalogueJobStatus.choices,
        default=CatalogueJobStatus.PENDING,
    )
    file_format = models.CharField(
        _("Format"),
        max_length=8,
        choices=CatalogueFileFormat.choices,
        # An undo has no file.
        blank=True,
    )
    language = models.CharField(
        _("Language"),
        max_length=10,
        help_text=_("The language of the file's instructions and the email."),
    )
    with_cost_price = models.BooleanField(_("With the cost price"))
    # The products as they were chosen: the list they were chosen from can
    # change before the file is written.
    product_ids = models.JSONField(_("Products"), default=list)
    requested_by_id = models.BigIntegerField(
        _("Requested by"),
        null=True,
        help_text=_(
            "Id of a platform staff account (public schema), not a store "
            "user. Read it through the matching accessor."
        ),
    )
    requested_by = StaffActor()
    done = models.PositiveIntegerField(_("Products written"), default=0)
    texts_left_out = models.PositiveIntegerField(
        _("Texts left out"),
        default=0,
        help_text=_("Texts longer than one cell of an Excel file can hold."),
    )
    file = models.FileField(
        _("File"),
        upload_to=catalogue_file_name,
        storage=_private_storage,
        max_length=255,
        blank=True,
        default="",
    )
    file_size = models.PositiveBigIntegerField(
        _("File Size (bytes)"), default=0
    )
    sha256 = models.CharField(
        _("SHA-256"), max_length=64, blank=True, default=""
    )
    error_code = models.CharField(
        _("Error"),
        max_length=16,
        choices=CatalogueJobError.choices,
        blank=True,
        default="",
    )
    expires_at = models.DateTimeField(_("Expires At"), null=True, blank=True)

    objects = CatalogueJobQuerySet.as_manager()
    #: Only of an import or the undo of one.
    catalogue_import: CatalogueImport

    class Meta(TypedModelMeta):
        verbose_name = _("Catalogue file")
        verbose_name_plural = _("Catalogue files")
        ordering = ["-created_at"]
        # ADMIN and OWNER, by the role rules (``tenant.auth_backends``).
        permissions = [
            ("import_catalogue", _("Can change products from a file"))
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(fields=["status", "expires_at"]),
        ]

    def __str__(self) -> str:
        return gettext("%(kind)s #%(id)s") % {
            "kind": self.get_kind_display(),
            "id": self.pk,
        }

    @property
    def total(self) -> int:
        """The products of the file, or of the undo."""
        if self.kind == CatalogueJobKind.EXPORT:
            return len(self.product_ids)
        return self.catalogue_import.rows_total

    @property
    def is_unfinished(self) -> bool:
        return self.status in (
            CatalogueJobStatus.PENDING,
            CatalogueJobStatus.RUNNING,
        )

    @property
    def is_within_expiry(self) -> bool:
        return self.expires_at is not None and self.expires_at > timezone.now()

    @property
    def is_downloadable(self) -> bool:
        return self.status == CatalogueJobStatus.READY and self.is_within_expiry
