from __future__ import annotations

from typing import Any, Self

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta

from product.enum.catalogue import (
    CatalogueJobStatus,
    CatalogueNameKind,
    CatalogueNameState,
    CataloguePictureState,
    CatalogueRowAction,
    CatalogueRowState,
    CatalogueSource,
)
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


class CatalogueImportQuerySet(models.QuerySet):
    def took_all_back(self) -> Self:
        """The undos that finished and have nothing left to try again: no
        product or name of theirs failed, being held by someone."""
        return self.filter(
            job__status=CatalogueJobStatus.DONE, failed=0
        ).exclude(names__in=CatalogueImportName.objects.all().failed())


class CatalogueImport(models.Model):
    """What an import, or the undo of one, has beside its ``CatalogueJob``.

    ``product.catalogue.imports`` is its only writer.
    """

    job = models.OneToOneField(
        CatalogueJob,
        on_delete=models.CASCADE,
        related_name="catalogue_import",
        verbose_name=_("Catalogue file"),
    )
    # The import that this one takes back, whose rows its own come from. It
    # has no file then (``product.catalogue.undoing``).
    undoes: models.ForeignKey[
        CatalogueImport | None, CatalogueImport | None
    ] = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        related_name="undos",
        verbose_name=_("Undoes"),
    )
    # While the file is checked or applied, and no longer: one at a time in
    # a store, whoever asks.
    is_busy = models.BooleanField(_("At work"), default=True)
    # Times the work was queued again since it last moved.
    resumed = models.PositiveSmallIntegerField(_("Resumed"), default=0)
    refusal = models.TextField(
        _("Why the file was refused"), blank=True, default=""
    )
    # Chosen at the upload.
    publish_new = models.BooleanField(
        _("Show new products in the store"), default=False, db_default=False
    )
    create_names = models.BooleanField(
        _("Create new brands, tags and attribute values"),
        default=False,
        db_default=False,
    )
    create_structure = models.BooleanField(
        _("Create new categories and attributes"),
        default=False,
        db_default=False,
    )
    replace_pictures = models.BooleanField(
        _("Replace the pictures of a product"), default=False, db_default=False
    )
    refetch_pictures = models.BooleanField(
        _("Fetch the pictures again"), default=False, db_default=False
    )
    # Whose export the file is; empty for one with our columns.
    source = models.CharField(
        _("Shop system"),
        max_length=16,
        choices=CatalogueSource.choices,
        blank=True,
        default="",
        db_default="",
    )
    # What such a file does not say and has to be asked, and what who uploaded
    # it answered (``product.catalogue.sources``).
    questions = models.JSONField(_("Questions"), null=True)
    answers = models.JSONField(_("Answers"), null=True)
    # What such a file calls our columns, for what is said of its rows.
    called = models.JSONField(
        _("Names of the columns"), default=dict, db_default={}
    )
    notices = models.JSONField(_("Notices"), default=list)
    rows_total = models.PositiveIntegerField(_("Rows"), default=0)
    # Kept when the rows go with the file.
    to_create = models.PositiveIntegerField(
        _("New products"), default=0, db_default=0
    )
    to_update = models.PositiveIntegerField(_("To change"), default=0)
    to_delete = models.PositiveIntegerField(
        _("To remove"), default=0, db_default=0
    )
    unchanged = models.PositiveIntegerField(_("Without a change"), default=0)
    with_errors = models.PositiveIntegerField(_("With errors"), default=0)
    with_warnings = models.PositiveIntegerField(_("With warnings"), default=0)
    left_out = models.PositiveIntegerField(
        _("Not imported"), default=0, db_default=0
    )
    may_alert = models.PositiveIntegerField(
        _("Can send an alert"),
        default=0,
        help_text=_("Products whose price drops or that are back in stock."),
    )
    created = models.PositiveIntegerField(_("Created"), default=0, db_default=0)
    applied = models.PositiveIntegerField(_("Applied"), default=0)
    deleted = models.PositiveIntegerField(_("Removed"), default=0, db_default=0)
    partly = models.PositiveIntegerField(_("Changed meanwhile"), default=0)
    failed = models.PositiveIntegerField(_("Failed"), default=0)
    # The pictures: to be fetched or taken over, those that came, and those
    # that did not.
    pictures_total = models.PositiveIntegerField(
        _("Pictures"), default=0, db_default=0
    )
    pictures_added = models.PositiveIntegerField(
        _("Pictures added"), default=0, db_default=0
    )
    pictures_failed = models.PositiveIntegerField(
        _("Pictures that failed"), default=0, db_default=0
    )
    # All that came, also of pictures that failed or were there already.
    pictures_bytes = models.PositiveBigIntegerField(
        _("Downloaded for the pictures (bytes)"), default=0, db_default=0
    )
    # The sites that get a pause (``product.catalogue.pauses``).
    sites = models.JSONField(
        _("Sites that do not answer"), default=dict, db_default={}
    )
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

    objects = CatalogueImportQuerySet.as_manager()
    #: The default manager of ``CatalogueImportRow``, narrowed to its rows.
    rows: models.Manager[CatalogueImportRow, CatalogueImportRowQuerySet]
    #: Its pictures, over all rows.
    pictures: models.Manager[
        CatalogueImportPicture, CatalogueImportPictureQuerySet
    ]
    #: The same of ``CatalogueImportName``.
    names: models.Manager[CatalogueImportName, CatalogueImportNameQuerySet]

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
    def is_undo(self) -> bool:
        return self.undoes_id is not None

    @property
    def can_be_undone(self) -> bool:
        """Whether there is something to take back, and its rows still say
        what: once, and never an undo."""
        return (
            not self.is_undo
            and self.can_give_back
            and not CatalogueImport.objects.filter(undoes=self)
            .took_all_back()
            .exists()
            and (
                self.rows.all().undoable().exists()
                or self.names.all().made().exists()
            )
        )

    @property
    def can_go_on_with_pictures(self) -> bool:
        """Whether pictures are left that failed or that a stop left, on an
        import that has nothing else to do and was not taken back; or whether
        a stop came before those of a product were put in their places. Once
        it downloaded all that one may, only files of the store can come."""
        left = self.pictures.all().left()
        if self.pictures_bytes >= settings.CATALOGUE_IMPORT_MAX_PICTURES_BYTES:
            left = left.filter(site="")
        return (
            not self.is_undo
            and self.can_give_back
            and not self.rows.all().waiting().exists()
            and not CatalogueImport.objects.filter(
                undoes=self, applied_at__isnull=False
            ).exists()
            and (left.exists() or self.rows.all().not_arranged().exists())
        )

    @property
    def gone_over(self) -> int:
        """The rows Apply has dealt with, however it went."""
        return (
            self.created
            + self.applied
            + self.deleted
            + self.partly
            + self.failed
        )

    @property
    def to_apply(self) -> int:
        """The rows Apply has to deal with."""
        return self.to_create + self.to_update + self.to_delete


#: The columns of a file that are about its pictures.
PICTURE_COLUMNS = (
    "images",
    *(f"image_alt_{code}" for code, _name in settings.LANGUAGES),
)

#: The rows that Apply has something to do for.
_APPLIED_BY = (
    CatalogueRowAction.CREATE,
    CatalogueRowAction.UPDATE,
    CatalogueRowAction.DELETE,
)


class CatalogueImportRowQuerySet(models.QuerySet):
    def waiting(self) -> Self:
        """The rows still to be applied, in the file's order."""
        return self.filter(
            action__in=_APPLIED_BY,
            state=CatalogueRowState.WAITING,
        ).order_by("number")

    def gone_over(self) -> Self:
        """The rows Apply has dealt with, however it went, in its order."""
        return (
            self.filter(action__in=_APPLIED_BY)
            .exclude(state=CatalogueRowState.WAITING)
            .order_by("number")
        )

    def written(self) -> Self:
        """The rows of which a value of the product was changed. One that was
        made had no values before, and a picture is no value."""
        return (
            self.filter(action=CatalogueRowAction.UPDATE)
            .exclude(wrote__contained_by=list(PICTURE_COLUMNS))
            .order_by("number")
        )

    def undoable(self) -> Self:
        """The rows that made a product or changed something of one."""
        return self.filter(
            Q(action=CatalogueRowAction.CREATE, product_id__isnull=False)
            | (Q(action=CatalogueRowAction.UPDATE) & ~Q(wrote=[]))
        )

    def not_arranged(self) -> Self:
        """The rows that were applied, whose pictures are not in their
        places."""
        return self.filter(
            pictures_wait=True,
            state__in=(CatalogueRowState.APPLIED, CatalogueRowState.PARTLY),
        )

    def not_written(self) -> Self:
        """The rows of which something was to be changed and was not."""
        return (
            self.filter(action__in=_APPLIED_BY)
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
    # gone, and a delete of products never waits for it. Empty for a new
    # product until it is made.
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
    # The file does not say what the stock was when it was made.
    sets_stock = models.BooleanField(
        _("Sets the stock whatever was sold"), default=False, db_default=False
    )
    # {column: [before, after]}, as cells hold them.
    changes = models.JSONField(_("Changes"), default=dict)
    # {column: before}, of those that name other rows, by their numbers.
    by_number = models.JSONField(_("Before, by number"), null=True)
    # When the row changes one of the price, its discount and its VAT, or the
    # highlights of one language, what it leaves of the others: {column:
    # value}, as a cell holds it.
    beside = models.JSONField(_("Prices beside the changes"), default=dict)
    # The price with VAT, [before, after], when the row touches it.
    with_vat = models.JSONField(_("Price with VAT"), null=True)
    # The columns of ``changes`` that Apply wrote. One that someone had set
    # to the same value is neither here nor in ``left``.
    wrote = models.JSONField(_("Written"), default=list)
    # {column: after}, of those Apply wrote that name other rows, by their
    # numbers.
    wrote_by_number = models.JSONField(
        _("Written, by number"), default=dict, db_default={}
    )
    # From the check until its pictures are in their places.
    pictures_wait = models.BooleanField(
        _("Pictures to do"), default=False, db_default=False
    )
    # The pictures of the product at the check: {"main": id, "images": {id:
    # {"image": its file, "alts": {language: text}}}}. One that is another by
    # now, or that is not here, is somebody else's.
    pictures_seen = models.JSONField(_("Pictures at the check"), null=True)
    # What the pictures of the product were like before, and what the import
    # made of them (``arranging.before_of``).
    pictures_before = models.JSONField(_("Pictures from before"), null=True)
    # The columns of ``changes`` that Apply left as they were.
    left = models.JSONField(_("Left as they were"), default=list)
    # [{"column", "text", "blocks"}], in the language of who uploaded it.
    problems = models.JSONField(_("Problems"), default=list)

    objects = CatalogueImportRowQuerySet.as_manager()
    #: The default manager of ``CatalogueImportPicture``, narrowed to its own.
    pictures: models.Manager[
        CatalogueImportPicture, CatalogueImportPictureQuerySet
    ]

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


class CatalogueImportPictureQuerySet(models.QuerySet):
    def waiting(self) -> Self:
        """The pictures still to be dealt with, those tried before last and
        those whose site was busy behind them. Not of a row that was not
        applied."""
        return self.filter(
            state=CataloguePictureState.WAITING,
            row__state__in=(
                CatalogueRowState.APPLIED,
                CatalogueRowState.PARTLY,
            ),
        ).order_by("busy", "tries", "pk")

    def left(self) -> Self:
        """The pictures that did not come, for whatever reason."""
        return self.filter(
            state__in=(
                CataloguePictureState.WAITING,
                CataloguePictureState.FAILED,
            ),
            row__state__in=(
                CatalogueRowState.APPLIED,
                CatalogueRowState.PARTLY,
            ),
        )


class CatalogueImportPicture(models.Model):
    """A picture that a row of an uploaded file names by its address."""

    catalogue_import = models.ForeignKey(
        CatalogueImport,
        on_delete=models.CASCADE,
        related_name="pictures",
        verbose_name=_("Catalogue import"),
    )
    row = models.ForeignKey(
        CatalogueImportRow,
        on_delete=models.CASCADE,
        related_name="pictures",
        verbose_name=_("Row"),
    )
    place = models.PositiveSmallIntegerField(_("Place"))
    address = models.TextField(_("Address"))
    # Where it is fetched from; empty for a file the store has.
    site = models.CharField(
        _("Site"), max_length=255, blank=True, default="", db_default=""
    )
    # {language: text}, those the row gives.
    alts = models.JSONField(_("Alt Text"), default=dict)
    # {language: text} from before, of those the import changed.
    alts_before = models.JSONField(_("Alt text from before"), default=dict)
    state = models.CharField(
        _("Status"),
        max_length=16,
        choices=CataloguePictureState.choices,
        default=CataloguePictureState.WAITING,
    )
    tries = models.PositiveSmallIntegerField(_("Tries"), default=0)
    # How often its site said that it is busy when it was asked for.
    busy = models.PositiveSmallIntegerField(
        _("Times the site was busy"), default=0
    )
    # In the language of who uploaded the file.
    why = models.TextField(
        _("Why it failed"), blank=True, default="", db_default=""
    )
    # Not a relation, as ``CatalogueImportRow.product_id``.
    image_id = models.BigIntegerField(_("Product Image"), null=True)

    objects = CatalogueImportPictureQuerySet.as_manager()

    class Meta(TypedModelMeta):
        verbose_name = _("Picture of a catalogue import")
        verbose_name_plural = _("Pictures of a catalogue import")
        ordering = ["row", "place"]
        constraints = [
            models.UniqueConstraint(
                fields=["row", "place"], name="product_import_picture_place"
            )
        ]
        indexes = [
            models.Index(
                fields=["catalogue_import", "state", "busy", "tries"],
                name="product_import_picture_todo_ix",
            )
        ]

    def __str__(self) -> str:
        return f"{self.row_id}: {self.place}"


class CatalogueImportNameQuerySet(models.QuerySet):
    def failed(self) -> Self:
        """The names of an undo that something else held: what stays for good
        says why."""
        return self.filter(state=CatalogueNameState.LEFT, stays="")

    def waiting(self) -> Self:
        """The names still to be made, each after what it needs."""
        return self.filter(state=CatalogueNameState.WAITING).order_by("pk")

    def made(self) -> Self:
        """The names the import made and the groups it gave a title."""
        return self.filter(
            state__in=(CatalogueNameState.CREATED, CatalogueNameState.CHANGED),
            made_id__isnull=False,
        )


class CatalogueImportName(models.Model):
    """A brand, tag, category, attribute, value or group that an uploaded
    file names and the store does not have, or a group it gives a title."""

    catalogue_import = models.ForeignKey(
        CatalogueImport,
        on_delete=models.CASCADE,
        related_name="names",
        verbose_name=_("Catalogue import"),
    )
    kind = models.CharField(
        _("Kind"), max_length=16, choices=CatalogueNameKind.choices
    )
    # As a cell holds it: a category's whole path, a value with its attribute.
    name = models.TextField(_("Name"))
    rows = models.PositiveIntegerField(_("Rows"))
    # A name the store or the file has that differs only in its accents or
    # its letter case: most likely what was meant.
    near = models.TextField(_("Close to"), blank=True, default="")
    # Of an attribute: products of one group differ by it.
    is_variant = models.BooleanField(_("Is Variant Axis"), default=False)
    # Of a group: {language: [before, after]}.
    titles = models.JSONField(_("Titles"), default=dict, blank=True)
    state = models.CharField(
        _("Status"),
        max_length=16,
        choices=CatalogueNameState.choices,
        default=CatalogueNameState.WAITING,
    )
    # Not a relation, as ``CatalogueImportRow.product_id``.
    made_id = models.BigIntegerField(_("Number"), null=True)
    # What the row it made was like then, by column: an undo removes one that
    # is still so. ``None`` when it made none.
    made_as = models.JSONField(_("As it was made"), null=True)
    # Of an undo: why the name is not removed.
    stays = models.TextField(
        _("Why it stays"), blank=True, default="", db_default=""
    )

    objects = CatalogueImportNameQuerySet.as_manager()

    class Meta(TypedModelMeta):
        verbose_name = _("Name in a catalogue import")
        verbose_name_plural = _("Names in a catalogue import")
        ordering = ["pk"]
        indexes = [
            models.Index(
                fields=["catalogue_import", "kind"],
                name="product_import_name_kind_ix",
            )
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.name}"
