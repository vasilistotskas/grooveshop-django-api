"""The page builder's data: documents, their versions, releases.

A **document** is the unit of editing and of publishing: the theme, a
section group (header, footer, ...), a template or a page the store
created. It holds a working copy (``draft``) that only the editor reads.
A **version** is an immutable snapshot of a document. A **release** is an
immutable map from document key to version, and it is the only thing the
public storefront reads, so publishing several documents is one row and a
rollback is a new row.

The structure of a document belongs to the storefront's block catalogue
(``builder.storefront``); Django never queries inside it. The columns
beside it (``block_types``, ``refs``, ``BuilderReference``) are derived at
write time so the questions Django does have, "which stores use this
block", "where is this product used", are indexed reads.

Staff are platform identities in the public schema, so every actor column
is a plain id read through ``StaffActor`` (``tenant.staff_actors``).
"""

from __future__ import annotations

import re
from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from parler.models import TranslatedFields
from simple_history.models import HistoricalRecords

from core.models import (
    SoftDeleteManager,
    SoftDeleteModel,
    TimeStampMixinModel,
    TranslatableModel,
)
from core.utils.files import (
    readable_file_name,
    sanitize_filename,
    unique_upload_name,
)
from meili.models import IndexMixin
from search.transliteration import (
    greeklish_shadow,
    greeklish_shadow_alt,
    greeklish_variants,
)
from tenant.staff_actors import (
    StaffActor,
    history_user_getter,
    history_user_setter,
)
lazy from user.models.account import UserAccount

#: Maximum length of an AI app's name stored on builder records
#: (matches ``allauth.idp.oidc.models.Client.name`` and ``Client.id``).
AGENT_MAX_LENGTH = 100


class DocumentKind(models.TextChoices):
    THEME = "theme", _("Theme")
    GROUP = "group", _("Section group")
    TEMPLATE = "template", _("Template")
    PAGE = "page", _("Page")


#: ``theme``, ``group:<name>``, ``template:<name>``, ``page:<slug>``.
THEME_KEY = "theme"
_NAME = r"[a-z0-9][a-z0-9_-]{0,63}"
_KEY_PATTERNS: dict[DocumentKind, re.Pattern[str]] = {
    DocumentKind.THEME: re.compile(THEME_KEY),
    DocumentKind.GROUP: re.compile(rf"group:{_NAME}"),
    DocumentKind.TEMPLATE: re.compile(rf"template:{_NAME}"),
    DocumentKind.PAGE: re.compile(rf"page:{_NAME}"),
}


def kind_of_key(key: str) -> DocumentKind | None:
    """The kind a document key names, or ``None`` for a malformed key."""
    for kind, pattern in _KEY_PATTERNS.items():
        if pattern.fullmatch(key):
            return kind
    return None


def empty_document() -> dict[str, Any]:
    return {"sections": {}, "order": []}


class BuilderDocument(SoftDeleteModel, TimeStampMixinModel):
    """One editable document and its working copy.

    Only pages are ever deleted (soft); the theme, groups and templates
    are fixed keys. Written only through ``builder.services``.
    """

    kind = models.CharField(
        _("Kind"), max_length=16, choices=DocumentKind.choices
    )
    key = models.CharField(_("Key"), max_length=80, unique=True)
    draft = models.JSONField(
        _("Draft"),
        default=empty_document,
        help_text=_("The working copy: the default-language content."),
    )
    draft_i18n = models.JSONField(
        _("Draft translations"),
        default=dict,
        db_default={},
        blank=True,
        help_text=_(
            "Sparse per-language overlay: {locale: {node id: {setting "
            "pointer: value}}}. Structure is never per language."
        ),
    )
    draft_revision = models.PositiveIntegerField(
        _("Draft revision"),
        default=1,
        db_default=1,
        help_text=_(
            "Moves with every change of the draft; a save names the "
            "revision it was made against (If-Match)."
        ),
    )
    draft_catalogue_hash = models.CharField(
        _("Catalogue hash"),
        max_length=128,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The storefront catalogue build the draft was last validated "
            "against."
        ),
    )
    published_revision = models.PositiveIntegerField(
        _("Published revision"),
        null=True,
        blank=True,
        help_text=_(
            "The draft revision the current release carries, empty when "
            "unknown (after a rollback, before a first publish). A draft "
            "with another revision has unpublished changes."
        ),
    )
    updated_by_staff_id = models.BigIntegerField(
        _("Updated by (staff)"),
        null=True,
        blank=True,
        help_text=_(
            "Id of the platform staff member who last saved the draft "
            "(public schema, not a store user)."
        ),
    )
    updated_by_staff = StaffActor()
    updated_by_agent = models.CharField(
        _("Updated by (AI app)"),
        max_length=AGENT_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The AI app that last saved the draft for the person named, as "
            "it was called then; empty when a person saved it."
        ),
    )

    objects = SoftDeleteManager()

    versions: RelatedManager[BuilderVersion]

    class Meta(TypedModelMeta):
        verbose_name = _("Builder document")
        verbose_name_plural = _("Builder documents")
        ordering = ["key"]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self) -> str:
        return self.key


class VersionKind(models.TextChoices):
    CHECKPOINT = "checkpoint", _("Named save")
    PUBLISH = "publish", _("Publish")
    RESTORE = "restore", _("Restore")


class _Immutable(models.Model):
    """A row that is written once. Retention deletes whole rows; nothing
    edits one."""

    class Meta(TypedModelMeta):
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValueError(f"{type(self).__name__} rows are immutable")
        super().save(*args, **kwargs)


class BuilderVersion(_Immutable):
    document = models.ForeignKey(
        BuilderDocument,
        on_delete=models.CASCADE,
        related_name="versions",
        verbose_name=_("Document"),
    )
    number = models.PositiveIntegerField(_("Number"))
    kind = models.CharField(
        _("Kind"),
        max_length=16,
        choices=VersionKind.choices,
        default=VersionKind.CHECKPOINT,
        db_default=VersionKind.CHECKPOINT,
    )
    data = models.JSONField(_("Data"))
    i18n = models.JSONField(_("Translations"), default=dict, db_default={})
    block_types = ArrayField(
        models.CharField(max_length=80),
        default=list,
        db_default=[],
        verbose_name=_("Block types"),
        help_text=_("Every type@version used, for the catalogue usage gate."),
    )
    refs = models.JSONField(
        _("References"),
        default=dict,
        db_default={},
        help_text=_("{kind: {target id: [node pointers]}}"),
    )
    catalogue_hash = models.CharField(_("Catalogue hash"), max_length=128)
    content_hash = models.CharField(
        _("Content hash"), max_length=64, help_text=_("sha256 of data+i18n")
    )
    size_bytes = models.PositiveIntegerField(_("Size (bytes)"))
    created_by_staff_id = models.BigIntegerField(
        _("Created by (staff)"), null=True, blank=True
    )
    created_by_staff = StaffActor()
    restored_from = models.PositiveIntegerField(
        _("Restored from"),
        null=True,
        blank=True,
        help_text=_(
            "The number of the version this one restores (kind restore)."
        ),
    )
    note = models.CharField(_("Note"), max_length=255, blank=True, default="")
    agent = models.CharField(
        _("AI app"),
        max_length=AGENT_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The AI app that made this change for the person named, as it "
            "was called then; empty when the person made it."
        ),
    )
    assistant = models.BooleanField(
        _("Kept from the assistant"),
        default=False,
        db_default=False,
        help_text=_(
            "The person kept this change from the editor's AI assistant."
        ),
    )
    created_at = models.DateTimeField(_("Created At"), auto_now_add=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Builder version")
        verbose_name_plural = _("Builder versions")
        ordering = ["document", "-number"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "number"],
                name="builder_version_unique_number",
            ),
        ]
        indexes = [
            GinIndex(fields=["block_types"], name="builder_version_blocks_gin"),
            models.Index(
                fields=["document", "content_hash"],
                name="builder_version_content_ix",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.document.key} v{self.number}"


class BuilderRelease(_Immutable):
    """What the public storefront reads: document key -> version id."""

    number = models.PositiveIntegerField(_("Number"), unique=True)
    versions = models.JSONField(
        _("Versions"), help_text=_("{document key: version id}")
    )
    published_by_staff_id = models.BigIntegerField(
        _("Published by (staff)"), null=True, blank=True
    )
    published_by_staff = StaffActor()
    published_at = models.DateTimeField(_("Published at"), default=timezone.now)
    note = models.CharField(_("Note"), max_length=255, blank=True, default="")
    rolled_back_from = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="rollbacks",
        verbose_name=_("Rolled back to"),
        help_text=_("The release whose versions this one restores."),
    )
    # Of the index beside the release, not of the release: the one column
    # written again, by ``page_text.rebuild`` alone. Empty until its page
    # texts are built by a release that knows the column.
    page_text_catalogue_hash = models.CharField(
        _("Catalogue hash of the page texts"),
        max_length=128,
        blank=True,
        default="",
        db_default="",
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Builder release")
        verbose_name_plural = _("Builder releases")
        ordering = ["-number"]

    def __str__(self) -> str:
        return f"#{self.number}"


class ScheduleStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    PUBLISHED = "published", _("Published")
    CANCELLED = "cancelled", _("Cancelled")
    FAILED = "failed", _("Failed")


class BuilderScheduledPublishQuerySet(
    models.QuerySet["BuilderScheduledPublish"]
):
    def failed_unacknowledged(self):
        """Schedules that failed and that nobody has acknowledged yet: what
        the store dashboard alerts on until someone has seen them."""
        return self.filter(
            status=ScheduleStatus.FAILED, acknowledged_at__isnull=True
        )


class BuilderScheduledPublish(TimeStampMixinModel):
    """A publish waiting for its time.

    What will go live is frozen when it is scheduled: the drafts were
    validated then and are held as versions (``versions``), so the release
    made at ``scheduled_for`` is what the merchant previewed, whatever is
    edited meanwhile. At that time the references are checked again (a
    product can be deleted in between) and a schedule that can no longer be
    released is marked ``failed`` with the problems in ``failure``, never
    half done. Written only through ``builder.scheduling``.
    """

    scheduled_for = models.DateTimeField(_("Scheduled for"))
    status = models.CharField(
        _("Status"),
        max_length=16,
        choices=ScheduleStatus.choices,
        default=ScheduleStatus.PENDING,
        db_default=ScheduleStatus.PENDING,
    )
    versions = models.JSONField(
        _("Versions"), help_text=_("{document key: version id}")
    )
    revisions = models.JSONField(
        _("Revisions"),
        help_text=_("{document key: draft revision it was taken from}"),
    )
    note = models.CharField(_("Note"), max_length=255, blank=True, default="")
    created_by_staff_id = models.BigIntegerField(
        _("Scheduled by (staff)"), null=True, blank=True
    )
    created_by_staff = StaffActor()
    executed_at = models.DateTimeField(_("Executed at"), null=True, blank=True)
    release = models.ForeignKey(
        BuilderRelease,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="schedules",
        verbose_name=_("Release"),
    )
    failure = models.JSONField(
        _("Failure"),
        default=list,
        db_default=[],
        blank=True,
        help_text=_("Why it could not be released: [{path, code, message}]"),
    )

    acknowledged_at = models.DateTimeField(
        _("Acknowledged at"),
        null=True,
        blank=True,
        help_text=_(
            "When someone saw that it failed. A failed schedule shows on the "
            "store dashboard until then."
        ),
    )
    acknowledged_by_staff_id = models.BigIntegerField(
        _("Acknowledged by (staff)"), null=True, blank=True
    )
    acknowledged_by_staff = StaffActor()

    objects = BuilderScheduledPublishQuerySet.as_manager()

    class Meta(TypedModelMeta):
        verbose_name = _("Scheduled publish")
        verbose_name_plural = _("Scheduled publishes")
        ordering = ["scheduled_for"]
        indexes = [
            # The mixin's ``%(class)s`` names are 37 characters here, past
            # the 32 an index name may have (models.E034).
            BTreeIndex(fields=["created_at"], name="builder_sched_created_ix"),
            BTreeIndex(fields=["updated_at"], name="builder_sched_updated_ix"),
            models.Index(
                fields=["status", "scheduled_for"],
                name="builder_sched_due_ix",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.scheduled_for:%Y-%m-%d %H:%M} ({self.status})"


class BuilderPreviewLink(TimeStampMixinModel):
    """A link that shows unpublished work to someone without an account.

    The drafts it names are frozen when it is made (``snapshots``,
    ``{document key: {data, i18n}}``), outside the version history: no
    ``BuilderVersion`` is created, so a link never changes numbering,
    retention or what a release can point at. Opened, the snapshots stand
    in for the current release's documents of the same keys
    (``builder.published.preview``). Only the SHA-256 of the token is
    stored, so a copy of the database cannot open anyone's link; the token
    itself is shown once, when the link is made. Expired links are deleted
    by ``builder.tasks.purge_expired_preview_links``. Written only through
    ``builder.preview_links``.
    """

    token_hash = models.CharField(
        _("Token hash"), max_length=64, unique=True, editable=False
    )
    snapshots = models.JSONField(
        _("Snapshots"),
        editable=False,
        help_text=_("{document key: {data, i18n}} as they were when shared"),
    )
    note = models.CharField(_("Note"), max_length=255, blank=True, default="")
    expires_at = models.DateTimeField(_("Expires at"))
    created_by_staff_id = models.BigIntegerField(
        _("Shared by (staff)"), null=True, blank=True
    )
    created_by_staff = StaffActor()
    agent = models.CharField(
        _("AI app"),
        max_length=AGENT_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The AI app that made this link for the person named, as it was "
            "called then; empty when the person made it."
        ),
    )
    agent_client_id = models.CharField(
        _("AI app id"),
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text=_(
            "The id of the AI app's OAuth client, which it cannot change: "
            "an app ends only the links that carry its own id."
        ),
    )

    #: The secret part of the address: set on a link just created, for the
    #: one answer that shows it.
    token: str

    class Meta(TypedModelMeta):
        verbose_name = _("Preview link")
        verbose_name_plural = _("Preview links")
        ordering = ["-created_at"]
        indexes = [
            BTreeIndex(fields=["created_at"], name="builder_plink_created_ix"),
            BTreeIndex(fields=["updated_at"], name="builder_plink_updated_ix"),
            models.Index(
                fields=["expires_at"], name="builder_plink_expires_ix"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.pk} ({self.expires_at:%Y-%m-%d %H:%M})"


class BuilderRewriteRun(_Immutable):
    """One run, in this store, of a command that rewrites stored documents in
    place (``builder.document_rewrite``): which command, when, and what a
    person decided for it. One invocation uses one id in every store it
    reaches. ``manage.py builder_rewrite_backups`` lists the runs a store
    holds, puts one back, and deletes one; nothing deletes a run on a
    schedule.
    """

    run = models.UUIDField(_("Run id"), unique=True, editable=False)
    command = models.CharField(_("Command"), max_length=64, editable=False)
    decisions = models.JSONField(
        _("Decisions"),
        default=dict,
        db_default={},
        editable=False,
        help_text=_(
            "What a person decided for this store in this run, as the "
            "decisions file stated it."
        ),
    )
    created_at = models.DateTimeField(_("Created At"), auto_now_add=True)

    backups: RelatedManager[BuilderRewriteBackup]
    #: Only on a row read with ``annotate(rows=Count("backups"))``.
    rows: int

    class Meta(TypedModelMeta):
        verbose_name = _("Rewrite run")
        verbose_name_plural = _("Rewrite runs")
        ordering = ["created_at", "pk"]

    def __str__(self) -> str:
        return f"{self.run} {self.command}"


class BuilderRewriteBackup(_Immutable):
    """What a rewrite in place replaced, so that it can be put back.

    The commands that move stored documents to a new shape change a draft
    and a version that is otherwise immutable, and keep no history. Before
    each row is rewritten, the columns about to be replaced are copied here,
    in the same transaction, under the run that replaces them.

    The database holds no constraint from a backup to its document or its
    version (``db_constraint=False``). A release from before this table
    deletes versions and pages knowing nothing of it, and a constraint would
    make those deletes fail for as long as a backup exists, so a store could
    not be rolled back to that release without first giving up its way back.
    Django still deletes a backup with its document or version; one left
    behind by other code has nothing to restore and goes at the next restore
    of its run.
    """

    run = models.ForeignKey(
        BuilderRewriteRun,
        on_delete=models.CASCADE,
        related_name="backups",
        verbose_name=_("Rewrite run"),
    )
    document = models.ForeignKey(
        BuilderDocument,
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="rewrite_backups",
        verbose_name=_("Document"),
    )
    version = models.ForeignKey(
        BuilderVersion,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="rewrite_backups",
        verbose_name=_("Version"),
        help_text=_("Empty for the document's draft."),
    )
    original = models.JSONField(
        _("Original"),
        editable=False,
        help_text=_("{column: value} of the row as it was before the run."),
    )
    rewritten_hash = models.CharField(
        _("Rewritten content hash"),
        max_length=64,
        editable=False,
        help_text=_(
            "sha256 of the content the run stored. A restore puts back only "
            "a row that still holds it."
        ),
    )

    class Meta(TypedModelMeta):
        verbose_name = _("Rewrite backup")
        verbose_name_plural = _("Rewrite backups")
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["run", "document", "version"],
                nulls_distinct=False,
                name="builder_backup_run_row_uniq",
            ),
        ]

    def __str__(self) -> str:
        source = f"version {self.version_id}" if self.version_id else "draft"
        return f"{self.run_id} document {self.document_id} {source}"


def document_label(key: str) -> str:
    """``Template: home`` for ``template:home``: what a person reads."""
    kind = kind_of_key(key)
    if kind is None:
        return key
    name = key.partition(":")[2]
    return f"{kind.label}: {name}" if name else str(kind.label)


class ReferenceKind(models.TextChoices):
    PRODUCT = "product", _("Product")
    CATEGORY = "category", _("Category")
    PAGE = "page", _("Page")
    MEDIA = "media", _("Media")
    BLOG_CATEGORY = "blogCategory", _("Blog category")
    CONTENT_PAGE = "contentPage", _("Content page")
    BLOG_POST = "blogPost", _("Blog post")
    TOPIC = "topic", _("Subscription Topic")
    PROMOTION = "promotion", _("Promotion")
    #: Not records: the lists a document asks for (``builder.data_sources``).
    #: ``target`` is a facet (``*``, ``category:<id>``, ``parent:<id>``).
    QUERY_PRODUCT = "queryProduct", _("Product list")
    QUERY_BLOG_POST = "queryBlogPost", _("Blog post list")
    QUERY_CATEGORY = "queryCategory", _("Category list")
    QUERY_BLOG_CATEGORY = "queryBlogCategory", _("Blog category list")
    QUERY_PROMOTION = "queryPromotion", _("Promotion list")


class BuilderReference(models.Model):
    """What the CURRENT release points at, rebuilt on every release.

    Lets a product, category or page admin warn "used on: home, header"
    before a delete. Derived: never edited, never the source of truth.
    """

    kind = models.CharField(
        _("Kind"), max_length=32, choices=ReferenceKind.choices
    )
    target = models.CharField(_("Target"), max_length=64)
    document = models.CharField(_("Document"), max_length=80)
    node_path = models.CharField(_("Node path"), max_length=512)

    class Meta(TypedModelMeta):
        verbose_name = _("Builder reference")
        verbose_name_plural = _("Builder references")
        ordering = ["kind", "target", "document", "node_path"]
        indexes = [
            models.Index(
                fields=["kind", "target"], name="builder_ref_target_ix"
            ),
            models.Index(fields=["document"], name="builder_ref_document_ix"),
        ]

    def __str__(self) -> str:
        return f"{self.kind}:{self.target} in {self.document}"


def asset_upload_path(instance: MediaAsset, filename: str) -> str:
    """A name of its own under ``uploads/builder/`` in the store's media
    directory, which media-stream serves like every other upload."""
    # The random part of a copied file goes first: cut short, it is not known
    # for one.
    return unique_upload_name(
        "uploads/builder", sanitize_filename(readable_file_name(filename))
    )


class MediaAsset(TranslatableModel, TimeStampMixinModel):
    """An image in the store's media library.

    A block's image setting stores this row's id (``ref:media``), never a
    URL, so the storefront knows the size to reserve before the file
    arrives (and to size ``srcset`` for), a translated ``alt``, and the
    focal point to crop around; and a used asset cannot disappear unseen.

    ``alt`` is a parler translation: the row stands alone and its text is
    one plain field, unlike a block's settings (a JSON overlay, because
    structure must not vary per language). Written only through
    ``builder.media_services``, which measures the file.
    """

    file = models.ImageField(
        _("File"), upload_to=asset_upload_path, max_length=255
    )
    width = models.PositiveIntegerField(
        _("Width"), editable=False, help_text=_("As a browser shows it, in px.")
    )
    height = models.PositiveIntegerField(
        _("Height"),
        editable=False,
        help_text=_("As a browser shows it, in px."),
    )
    mime = models.CharField(_("Type"), max_length=32, editable=False)
    size_bytes = models.PositiveIntegerField(_("Size (bytes)"), editable=False)
    focal_x = models.FloatField(
        _("Focal point X"),
        default=0.5,
        db_default=0.5,
        help_text=_("0 is the left edge, 1 the right."),
    )
    focal_y = models.FloatField(
        _("Focal point Y"),
        default=0.5,
        db_default=0.5,
        help_text=_("0 is the top edge, 1 the bottom."),
    )
    content_hash = models.CharField(
        _("Content hash"),
        max_length=64,
        blank=True,
        default="",
        db_default="",
        editable=False,
        help_text=_(
            "SHA-256 of the file: the same image uploaded or imported twice "
            "is one asset."
        ),
    )
    uploaded_by_staff_id = models.BigIntegerField(
        _("Uploaded by (staff)"), null=True, blank=True
    )
    uploaded_by_staff = StaffActor()

    translations = TranslatedFields(
        alt=models.CharField(
            _("Alt text"), max_length=255, blank=True, default=""
        )
    )

    #: Translated (parler): read and written in the current language.
    alt: str
    #: Set by the upload views on the asset they answer with.
    duplicate: bool

    class Meta(TypedModelMeta):
        verbose_name = _("Media asset")
        verbose_name_plural = _("Media assets")
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(focal_x__gte=0, focal_x__lte=1)
                & models.Q(focal_y__gte=0, focal_y__lte=1),
                name="builder_asset_focal_in_unit_square",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(fields=["content_hash"], name="builder_asset_hash_ix"),
        ]

    def __str__(self) -> str:
        return readable_file_name(str(self.file))


class FormOfAddress(models.TextChoices):
    FORMAL = "formal", _("Formal")
    INFORMAL = "informal", _("Informal")


class BrandGuide(TimeStampMixinModel):
    """The store's brand voice and wording rules, one row per store schema.

    Read by the editor assistant, ``/mcp/admin`` tools and (when
    ``CHAT_BRAND_GUIDE_ENABLED`` is on) the shoppers' chat assistant so
    generated copy and chat replies match the store's tone, form of address
    and protected terminology. One row holds every language in
    ``languages`` so a single history entry versions the whole guide and a
    restore is atomic. Written only through ``builder.brand_guide``.
    """

    form_of_address = models.CharField(
        _("Form of address"),
        max_length=16,
        choices=FormOfAddress.choices,
        default=FormOfAddress.FORMAL,
        db_default=FormOfAddress.FORMAL,
        help_text=_(
            "Whether Greek copy addresses shoppers formally (εσείς) or "
            "informally (εσύ)."
        ),
    )
    never_translate = models.JSONField(
        _("Never translate"),
        default=list,
        db_default=[],
        blank=True,
        help_text=_(
            "Terms (brand names, product lines) kept verbatim across languages."
        ),
    )
    languages = models.JSONField(
        _("Languages"),
        default=dict,
        db_default={},
        blank=True,
        help_text=_(
            "Per-language guidance: {lang: {about, tone, avoid, examples}}."
        ),
    )
    revision = models.PositiveIntegerField(
        _("Revision"),
        default=1,
        db_default=1,
        help_text=_(
            "Moves with every change; a save or restore names the revision "
            "it was made against (If-Match)."
        ),
    )
    updated_by_staff_id = models.BigIntegerField(
        _("Updated by (staff)"),
        null=True,
        blank=True,
        help_text=_(
            "Id of the platform staff member who last saved this guide "
            "(public schema, not a store user). Read it through "
            "``updated_by_staff``."
        ),
    )
    updated_by_staff = StaffActor()

    history = HistoricalRecords(
        history_user_id_field=models.BigIntegerField(null=True),
        history_user_getter=history_user_getter,
        history_user_setter=history_user_setter,
    )

    #: simple_history reads these off the instance a save writes.
    _history_user: UserAccount
    _change_reason: str

    class Meta(TypedModelMeta):
        verbose_name = _("Brand guide")
        verbose_name_plural = _("Brand guides")
        constraints = [
            models.UniqueConstraint(
                models.Value(1),
                name="builder_brand_guide_singleton",
            ),
        ]
        indexes = [*TimeStampMixinModel.Meta.indexes]

    def __str__(self) -> str:
        return f"Brand guide (rev {self.revision})"


class BuilderPageText(IndexMixin):
    """Plain text of each released page or template per language, rebuilt on
    every release from the pinned catalogue and indexed in Meilisearch for
    store brain retrieval. Derived: never edited directly.
    """

    SOURCE_CHOICES = (
        (DocumentKind.PAGE, DocumentKind.PAGE.label),
        (DocumentKind.TEMPLATE, DocumentKind.TEMPLATE.label),
    )

    document_key = models.CharField(_("Document key"), max_length=80)
    name = models.CharField(_("Name"), max_length=80)
    source = models.CharField(
        _("Source"), max_length=16, choices=SOURCE_CHOICES
    )
    language_code = models.CharField(_("Language code"), max_length=15)
    title = models.CharField(_("Title"), max_length=255, blank=True, default="")
    body = models.TextField(_("Body"), blank=True, default="")
    updated_at = models.DateTimeField(_("Updated at"), auto_now=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Builder page text")
        verbose_name_plural = _("Builder page texts")
        constraints = [
            models.UniqueConstraint(
                fields=["document_key", "language_code"],
                name="builder_page_text_unique",
            ),
        ]

    class MeiliMeta(IndexMixin.MeiliMeta):
        displayed_fields = (
            "id",
            "name",
            "source",
            "title",
            "body",
            "language_code",
        )
        searchable_fields = (
            "title",
            "title_greeklish",
            "title_greeklish_alt",
            "title_greeklish_variants",
            "body",
            "body_greeklish",
            "body_greeklish_alt",
        )
        filterable_fields = ("language_code",)
        typo_tolerance = {
            "enabled": True,
            "minWordSizeForTypos": {"oneTypo": 4, "twoTypos": 8},
            "disableOnWords": [],
            "disableOnAttributes": [],
        }
        search_cutoff_ms = 1500

    @classmethod
    def get_additional_meili_fields(cls):
        return {
            "title_greeklish": lambda obj: greeklish_shadow(obj.title),
            "title_greeklish_alt": lambda obj: greeklish_shadow_alt(obj.title),
            "title_greeklish_variants": lambda obj: greeklish_variants(
                obj.title
            ),
            "body_greeklish": lambda obj: greeklish_shadow(obj.body),
            "body_greeklish_alt": lambda obj: greeklish_shadow_alt(obj.body),
        }

    def meili_filter(self) -> bool:
        return bool(self.body.strip())

    def __str__(self) -> str:
        return f"{self.document_key} ({self.language_code})"
