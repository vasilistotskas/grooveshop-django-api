from __future__ import annotations

from typing import Any, Self

from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from product.enum.catalogue import CatalogueRowAction, CatalogueRowState
from product.models.catalogue_job import CatalogueJob
from tenant.staff_actors import StaffActor
from tenant.storage import TenantPrivateFileSystemStorage


def _private_storage() -> Any:
    """The store's private storage; a callable, as ``CatalogueJob.file``'s."""
    return TenantPrivateFileSystemStorage()


def catalogue_report_name(
    catalogue_import: CatalogueImport, filename: str = ""
) -> str:
    """Where the report of the import's problems is, known from the row
    alone."""
    return f"catalogue/{catalogue_import.job.uuid}-report.xlsx"


class CatalogueImport(models.Model):
    """What an import has beside its ``CatalogueJob``.

    ``product.catalogue.imports`` is its only writer.
    """

    job = models.OneToOneField(
        CatalogueJob,
        on_delete=models.CASCADE,
        related_name="catalogue_import",
        verbose_name=_("Catalogue file"),
    )
    # While the file is checked or applied, and no longer: one at a time in
    # a store, whoever asks.
    is_busy = models.BooleanField(_("At work"), default=True)
    # Times the work was queued again since it last moved.
    resumed = models.PositiveSmallIntegerField(_("Resumed"), default=0)
    refusal = models.TextField(
        _("Why the file was refused"), blank=True, default=""
    )
    notices = models.JSONField(_("Notices"), default=list)
    rows_total = models.PositiveIntegerField(_("Rows"), default=0)
    # Kept when the rows go with the file.
    to_update = models.PositiveIntegerField(_("To change"), default=0)
    unchanged = models.PositiveIntegerField(_("Without a change"), default=0)
    with_errors = models.PositiveIntegerField(_("With errors"), default=0)
    with_warnings = models.PositiveIntegerField(_("With warnings"), default=0)
    may_alert = models.PositiveIntegerField(
        _("Can send an alert"),
        default=0,
        help_text=_("Products whose price drops or that are back in stock."),
    )
    applied = models.PositiveIntegerField(_("Applied"), default=0)
    partly = models.PositiveIntegerField(_("Changed meanwhile"), default=0)
    failed = models.PositiveIntegerField(_("Failed"), default=0)
    report = models.FileField(
        _("Report"),
        upload_to=catalogue_report_name,
        storage=_private_storage,
        max_length=255,
        blank=True,
        default="",
    )
    applied_by_id = models.BigIntegerField(
        _("Applied by"),
        null=True,
        help_text=_(
            "Id of a platform staff account (public schema), not a store "
            "user. Read it through the matching accessor."
        ),
    )
    applied_by = StaffActor()
    applied_at = models.DateTimeField(_("Applied at"), null=True, blank=True)

    #: The default manager of ``CatalogueImportRow``, narrowed to its rows.
    rows: models.Manager[CatalogueImportRow, CatalogueImportRowQuerySet]

    class Meta(TypedModelMeta):
        verbose_name = _("Catalogue import")
        verbose_name_plural = _("Catalogue imports")
        constraints = [
            models.UniqueConstraint(
                fields=["is_busy"],
                condition=Q(is_busy=True),
                name="product_one_import_at_a_time",
            )
        ]

    def __str__(self) -> str:
        return str(self.job)

    @property
    def has_report(self) -> bool:
        """Whether the rows with errors can be downloaded."""
        return bool(self.report) and self.job.is_within_expiry

    @property
    def can_give_back(self) -> bool:
        """Whether its rows still hold what an import that ended changed, and
        what it did not, for who downloads it."""
        return (
            self.applied_at is not None
            and not self.is_busy
            and bool(self.job.file)
            and self.job.is_within_expiry
        )

    @property
    def gone_over(self) -> int:
        """The rows Apply has dealt with, however it went."""
        return self.applied + self.partly + self.failed


class CatalogueImportRowQuerySet(models.QuerySet):
    def waiting(self) -> Self:
        """The rows still to be applied, in the file's order."""
        return self.filter(
            action=CatalogueRowAction.UPDATE, state=CatalogueRowState.WAITING
        ).order_by("number")

    def gone_over(self) -> Self:
        """The rows Apply has dealt with, however it went, in its order."""
        return (
            self.filter(action=CatalogueRowAction.UPDATE)
            .exclude(state=CatalogueRowState.WAITING)
            .order_by("number")
        )

    def written(self) -> Self:
        """The rows of which something was changed on the product."""
        return self.exclude(wrote=[]).order_by("number")

    def not_written(self) -> Self:
        """The rows of which something was to be changed and was not."""
        return (
            self.filter(action=CatalogueRowAction.UPDATE)
            .exclude(state=CatalogueRowState.APPLIED)
            .order_by("number")
        )


class CatalogueImportRow(models.Model):
    """One row of an uploaded file: what it would change and what is wrong."""

    catalogue_import = models.ForeignKey(
        CatalogueImport,
        on_delete=models.CASCADE,
        related_name="rows",
        verbose_name=_("Catalogue import"),
    )
    number = models.PositiveIntegerField(_("Row"))
    code = models.CharField(_("Code"), max_length=255, blank=True, default="")
    # Not a relation: the row says what was there, also of a product that is
    # gone, and a delete of products never waits for it.
    product_id = models.BigIntegerField(_("Product"), null=True)
    action = models.CharField(
        _("Action"), max_length=16, choices=CatalogueRowAction.choices
    )
    state = models.CharField(
        _("Status"),
        max_length=16,
        choices=CatalogueRowState.choices,
        default=CatalogueRowState.WAITING,
    )
    may_alert = models.BooleanField(_("Can send an alert"), default=False)
    # {column: [before, after]}, as cells hold them.
    changes = models.JSONField(_("Changes"), default=dict)
    # Of the price, its discount and its VAT, what the row leaves as it is
    # when it changes another of them: {column: value}, as a cell holds it.
    beside = models.JSONField(_("Prices beside the changes"), default=dict)
    # The price with VAT, [before, after], when the row touches it.
    with_vat = models.JSONField(_("Price with VAT"), null=True)
    # The columns of ``changes`` that Apply wrote. One that someone had set
    # to the same value is neither here nor in ``left``.
    wrote = models.JSONField(_("Written"), default=list)
    # The columns of ``changes`` that Apply left as they were.
    left = models.JSONField(_("Left as they were"), default=list)
    # [{"column", "text", "blocks"}], in the language of who uploaded it.
    problems = models.JSONField(_("Problems"), default=list)

    objects = CatalogueImportRowQuerySet.as_manager()

    class Meta(TypedModelMeta):
        verbose_name = _("Row of a catalogue import")
        verbose_name_plural = _("Rows of a catalogue import")
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(
                fields=["catalogue_import", "number"],
                name="product_import_row_number",
            )
        ]
        indexes = [
            models.Index(
                fields=["catalogue_import", "action", "state", "number"],
                name="product_import_row_todo_ix",
            )
        ]

    def __str__(self) -> str:
        return f"{self.number}: {self.code}"
