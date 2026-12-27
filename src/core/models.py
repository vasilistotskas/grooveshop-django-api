from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Self

from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, models, transaction
from django.db.models import F, Func, JSONField, Max, Q, Value
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from mptt.models import MPTTModel, MPTTOptions
from parler import models as parler

from core.cache.models import CachePurgeLog  # noqa: F401
from core.fields.plain_text import PlainTextField
from core.mixins import SoftDeleteManagerMixin, SoftDeleteQuerySetMixin
from core.utils.translations import parler_options


class JSONBConcat(Func):
    """Postgres jsonb ``||`` — a shallow merge of the right into the left.

    Django has no built-in for the operator. Rendering it as an
    expression keeps the merge server-side, which is the whole point:
    the row is never read into Python first, so there is no window in
    which another writer's keys can be lost.

    Shallow by design, matching ``dict.update``: a nested object on both
    sides is replaced, not deep-merged.
    """

    arg_joiner = " || "
    template = "%(expressions)s"
    output_field = JSONField()


class TranslatableModel(parler.TranslatableModel):
    """The base of every model with translated texts.

    ``__str__`` reads such a text with
    ``safe_translation_getter(field, any_language=True)`` and has words of its
    own for a row without one: staff read the name of a row in whichever
    language it was written, and never an error
    (``tests/unit/core/test_names_of_translated_rows.py``).
    """

    class Meta(TypedModelMeta):
        abstract = True

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Delete the row and keep its texts on this instance, as Django keeps
        its columns: the admin's history names a row after it is deleted, when
        parler can read nothing it did not read before, not even that there is
        no text."""
        options = parler_options(self)
        models.prefetch_related_objects(
            [self], *(meta.rel_name for meta in options)
        )
        for meta in options:
            self._read_prefetched_translations(meta=meta)
        return super().delete(*args, **kwargs)


class SeoTranslationModel(models.Model):
    """Abstract holder of the per-language SEO fields (title, description,
    keywords).

    These belong on a model's parler TRANSLATIONS model, never on the
    shared row: a bilingual store otherwise serves one language's
    ``<title>`` and meta description on every locale's URL.

    Parler builds the translations model in one of two ways, and this
    serves both from one declaration:

    * an explicit ``TranslatedFieldsModel`` subclass inherits it —
      ``class ProductTranslation(TranslatedFieldsModel,
      SeoTranslationModel)``. ``TranslatedFieldsModelBase`` skips
      abstract classes, and ``get_translated_fields`` reads
      ``_meta.local_fields``, which carries fields inherited from an
      abstract parent, so parler proxies them like any other.
    * a ``TranslatedFields(...)`` declaration cannot take a base class
      (``create_translations_model`` always builds on
      ``TranslatedFieldsModel`` alone), so it receives fresh copies:
      ``TranslatedFields(name=..., **SeoTranslationModel.translated_fields())``.
    """

    # ``db_default`` as well as ``default``: these columns are added to
    # tables that already exist, and the release still serving during a
    # deploy inserts without them (``docs/migrations.md``).
    seo_title = models.CharField(
        _("Seo Title"), max_length=70, blank=True, default="", db_default=""
    )
    # PlainTextField, not TextField: this lands verbatim inside
    # ``<meta name="description" content="...">``, where markup cannot
    # render and only corrupts the snippet.
    seo_description = PlainTextField(
        _("Seo Description"),
        max_length=300,
        blank=True,
        default="",
        db_default="",
    )
    seo_keywords = models.CharField(
        _("Seo Keywords"),
        max_length=255,
        blank=True,
        default="",
        db_default="",
    )

    class Meta:
        abstract = True

    @classmethod
    def translated_fields(cls) -> dict[str, models.Field]:
        """Unbound copies of the SEO fields, for ``TranslatedFields``.

        ``Field.clone()`` rebuilds each field from its ``deconstruct()``,
        so every caller gets its own instance — one field object cannot
        be attached to two models.
        """
        return {field.name: field.clone() for field in cls._meta.local_fields}


class SortableModel(models.Model):
    """
    A row with a place in a list: the rows that share the values of
    ``ordering_scope``, ordered by ``sort_order`` and then by primary key.

    Only the order of the places means anything. A deletion leaves a gap, and
    two rows added at the same moment can get the same place, which the key
    then settles: so nobody waits for anybody, and a place is never shown as a
    rank. Every order by ``sort_order`` ends with the key
    (``tests/unit/core/test_places_in_a_list.py``). MPTT puts categories in
    their tree by the same two fields (``order_insertion_by``), so who reads
    the tree and who reads the places see one order. Except for a new category
    that brings a place another one has: it has no key yet when MPTT looks for
    its spot, so the tree has it before the older one and the list after it,
    until ``put_in_order`` parts them. Without a place it goes last, and since
    categories take turns (``TreeModel``) it then shares none.
    """

    #: The fields whose values the rows of one list share, such as the product
    #: of a photo. None: every row of the model is of one list.
    ordering_scope: ClassVar[tuple[str, ...]] = ()

    # ``blank``: a new row goes last, so a form posts it empty (a sortable
    # inline hides the box, and only a drag fills it).
    sort_order = models.IntegerField(_("Sort Order"), null=True, blank=True)

    class Meta(TypedModelMeta):
        abstract = True
        indexes = [
            BTreeIndex(fields=["sort_order"], name="%(class)s_sort_order_ix"),
        ]

    def save(
        self, *, update_fields: Iterable[str] | None = None, **kwargs: Any
    ) -> None:
        """Save the row. A new one without a place, or one given to another
        list, goes last in its list; a new one that brings a place keeps it."""
        if self._state.adding:
            goes_last = self.sort_order is None
        else:
            goes_last = (
                update_fields is None
                or not {*self.ordering_scope}.isdisjoint(update_fields)
            ) and self._is_new_to_its_list()
        if not goes_last:
            super().save(update_fields=update_fields, **kwargs)
            return
        with transaction.atomic():
            lock_trees_of(type(self))
            last = self.get_ordering_queryset().aggregate(
                last=Max("sort_order")
            )["last"]
            self.sort_order = 0 if last is None else last + 1
            if update_fields is not None:
                update_fields = {*update_fields, "sort_order"}
            super().save(update_fields=update_fields, **kwargs)

    def _is_new_to_its_list(self) -> bool:
        return (
            bool(self.ordering_scope)
            and not self.get_ordering_queryset().filter(pk=self.pk).exists()
        )

    @classmethod
    def _scope_columns(cls) -> list[str]:
        columns = {
            each.name: each.attname for each in cls._meta.concrete_fields
        }
        return [columns[name] for name in cls.ordering_scope]

    def _list(self) -> tuple[Any, ...]:
        """Which list the row is of: its values of ``ordering_scope``."""
        return tuple(getattr(self, name) for name in self._scope_columns())

    def get_ordering_queryset(self) -> models.QuerySet[Self]:
        """The rows of this one's list."""
        return type(self)._base_manager.filter(
            **dict(zip(self._scope_columns(), self._list(), strict=True))
        )

    @classmethod
    @transaction.atomic
    def put_in_order(cls, pks: Sequence[Any]) -> dict[Any, int]:
        """Show the rows *pks* in this order, each in the list it is of. They
        share out among themselves the spots they had there, so a page or a
        filtered part of a list can be put in order too. The places stay the
        ones the list has, gaps and all, so only rows that move are written;
        where two rows share one, or a row has none, they are counted anew
        from 0. Returns the places by key.

        The rows are saved, not updated, for the signals that purge the caches
        and move a category in its tree."""
        lock_trees_of(cls)
        wanted = {pk: rank for rank, pk in enumerate(pks)}
        lists = {
            row._list(): row
            for row in cls._base_manager.filter(pk__in=wanted).order_by("pk")
        }
        places: dict[Any, int] = {}
        for one in lists.values():
            rows = sorted(
                one.get_ordering_queryset().select_for_update().order_by("pk"),
                key=lambda row: (row.sort_order is None, row.sort_order),
            )
            numbers: Sequence[int] = [
                row.sort_order for row in rows if row.sort_order is not None
            ]
            if len({*numbers}) < len(rows):
                numbers = range(len(rows))
            named = iter(
                sorted(
                    (row for row in rows if row.pk in wanted),
                    key=lambda row: wanted[row.pk],
                )
            )
            for place, row in zip(numbers, rows, strict=True):
                if row.pk in wanted:
                    row = next(named)
                places[row.pk] = place
                if row.sort_order != place:
                    row.sort_order = place
                    row.save(update_fields=["sort_order"])
        return places


class TreeModel(MPTTModel):
    """A node of a tree whose writers take turns.

    MPTT numbers the nodes of a tree (``lft``, ``rght``, ``tree_id``): one that
    comes, goes or moves writes the numbers of the others. Two such writes at
    once would number from what the other is changing, or each wait for rows
    that the other holds. One lock for each model and store, taken before the
    first number is read and held to the commit, is enough: nothing else
    writes them, and a save that moves no node takes none.

    It comes before the lock of a row (``lock_trees_of``). A deletion that
    holds the tree waits for a row someone is saving, who must not then want
    the tree.
    """

    #: Added to the model by MPTT's metaclass, and to each row it loads.
    _mptt_meta: MPTTOptions
    _mptt_cached_fields: dict[str, Any]

    class Meta(TypedModelMeta):
        abstract = True

    @classmethod
    def lock_tree(cls) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"tree:{connection.schema_name}:{cls._meta.label_lower}"],
            )

    def _moves_in_the_tree(self) -> bool:
        """As ``MPTTModel.save`` decides it. A place that was not loaded has
        not changed. A parent that was not is loaded here, as there, and MPTT
        then writes the node's place in the tree again."""
        if self._state.adding:
            return True
        value_of = self._mptt_meta.get_raw_field_value
        value_of(self, self._mptt_meta.parent_attr)
        not_loaded = {
            field.name
            for field in self._meta.concrete_fields
            if field.attname in self.get_deferred_fields()
        }
        return any(
            before != value_of(self, name)
            for name, before in self._mptt_cached_fields.items()
            if name not in not_loaded
        )

    def save(self, *args: Any, **kwargs: Any) -> None:
        with transaction.atomic():
            if self._moves_in_the_tree():
                self.lock_tree()
                # MPTT reads the node's own numbers again, not its parent's.
                parent = getattr(self, self._mptt_meta.parent_attr)
                if parent is not None:
                    parent.refresh_from_db(fields=self._mptt_meta.tree_fields)
            super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        self.lock_tree()
        return super().delete(*args, **kwargs)


def lock_trees_of(*models_: type[models.Model]) -> None:
    """Take the lock of each tree among *models_*, before a row of them is
    locked by who may move or delete it. Always in one order, so two who need
    the same trees never wait for each other."""
    trees = {model for model in models_ if issubclass(model, TreeModel)}
    for tree in sorted(trees, key=lambda model: model._meta.label):
        tree.lock_tree()


class TimeStampMixinModel(models.Model):
    """
    Abstract model that adds created_at and updated_at timestamps.
    """

    created_at = models.DateTimeField(_("Created At"), auto_now_add=True)
    updated_at = models.DateTimeField(_("Updated At"), auto_now=True)

    class Meta(TypedModelMeta):
        abstract = True
        indexes = [
            BTreeIndex(fields=["created_at"], name="%(class)s_created_at_ix"),
            BTreeIndex(fields=["updated_at"], name="%(class)s_updated_at_ix"),
        ]


class FeaturePauseModel(models.Model):
    """A span during which the store had an optional feature switched off.

    One concrete subclass per feature, in that feature's own app, so the
    time a feature was off never counts against what it holds: a gift
    card's validity, a loyalty point's age. At most one span is open
    (``ended_at`` empty) at a time, enforced by the database.
    """

    started_at = models.DateTimeField(_("Started At"))
    ended_at = models.DateTimeField(_("Ended At"), null=True, blank=True)

    class Meta(TypedModelMeta):
        abstract = True
        ordering = ["-started_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["ended_at"],
                condition=Q(ended_at__isnull=True),
                nulls_distinct=False,
                name="%(app_label)s_%(class)s_one_open_span",
            ),
        ]

    @classmethod
    def open_at(cls, moment: datetime) -> None:
        """Open a span at ``moment`` unless one is open already."""
        if not cls._default_manager.filter(ended_at__isnull=True).exists():
            cls._default_manager.create(started_at=moment)

    @classmethod
    def close_at(cls, moment: datetime) -> Self | None:
        """Close the open span at ``moment`` and return it, if any."""
        with transaction.atomic():
            span = (
                cls._default_manager.select_for_update()
                .filter(ended_at__isnull=True)
                .first()
            )
            if span is None:
                return None
            span.ended_at = moment
            span.save(update_fields=["ended_at"])
            return span

    @classmethod
    def active_cutoff(cls, moment: datetime, span: timedelta) -> datetime:
        """The point before ``moment`` from which ``span`` of time with
        the feature ON has passed: anything older than it has been
        live for longer than ``span``, the off time not counted.

        In UTC throughout: arithmetic within one time zone is wall clock,
        so it would be an hour out across a daylight saving change.
        """
        remaining = span
        moment = moment.astimezone(UTC)
        cursor = moment
        for pause in cls._default_manager.filter(
            started_at__lt=moment
        ).order_by("-started_at"):
            ended_at = pause.ended_at or moment
            end = min(ended_at.astimezone(UTC), cursor)
            live = cursor - end
            if live >= remaining:
                return cursor - remaining
            remaining -= live
            cursor = min(pause.started_at.astimezone(UTC), cursor)
        return cursor - remaining


class UUIDModel(models.Model):
    """
    Abstract model that adds a unique UUID field.
    """

    uuid = models.UUIDField(
        default=uuid.uuid4, editable=False, unique=True, verbose_name=_("UUID")
    )

    class Meta(TypedModelMeta):
        abstract = True


class PublishedQuerySet(models.QuerySet):
    """
    QuerySet for PublishableModel that provides a published() filter.
    """

    def published(self):
        today = timezone.now()
        return self.filter(
            Q(published_at__lte=today, is_published=True)
            | Q(published_at__isnull=True, is_published=True)
        )


PublishableManager = models.Manager.from_queryset(PublishedQuerySet)


class PublishableModel(models.Model):
    """
    Abstract model that adds published_at and is_published fields.
    """

    published_at = models.DateTimeField(
        _("Published At"), null=True, blank=True
    )
    is_published = models.BooleanField(_("Is Published"), default=False)

    objects = PublishableManager()

    class Meta(TypedModelMeta):
        abstract = True
        indexes = [
            BTreeIndex(
                fields=["published_at"], name="%(class)s_published_at_ix"
            ),
            BTreeIndex(
                fields=["is_published"], name="%(class)s_is_published_ix"
            ),
        ]

    def save(self, *args, **kwargs):
        if self.is_published and self.published_at is None:
            self.published_at = timezone.now()
        super().save(*args, **kwargs)

    @property
    def is_live(self) -> bool:
        """Whether ``published()`` serves this row now: published, and its
        date not in the future."""
        return self.is_published and (
            self.published_at is None or self.published_at <= timezone.now()
        )


class SweepCursor(models.Model):
    """How far a periodic sweep over a window of time has got, per store.

    A sweep acts on the rows whose date fell in ``(position, now]``
    (``core.sweeps``) and moves the position only after the work ran, so
    a run that fails repeats its window. Kept in Postgres, not the cache:
    the cache fails open (``core.cache_backend.CustomCache``: an unreachable
    Redis reads as a miss and drops the write), so a cursor there was lost
    with every outage, and the sweep fell back to a fixed window: missing
    what went live before it, repeating what came after.

    ``core`` is a shared app, so the table is in ``public`` and names the
    store whose sweep it is.
    """

    schema_name = models.CharField(_("Schema"), max_length=63)
    name = models.CharField(_("Sweep"), max_length=80)
    position = models.DateTimeField(_("Swept up to"))

    class Meta(TypedModelMeta):
        verbose_name = _("Sweep cursor")
        verbose_name_plural = _("Sweep cursors")
        constraints = [
            models.UniqueConstraint(
                fields=["schema_name", "name"], name="sweep_cursor_unique"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.schema_name}:{self.name} @ {self.position.isoformat()}"


class UnreferencedFile(models.Model):
    """An upload no row of any table names, and since when.

    What the grace period of ``core.unreferenced_files`` counts from: a
    file's own date says when it was uploaded, not when the last page
    stopped showing it. A name that is referenced again loses its row.

    ``core`` is a shared app, so the table is in ``public`` and names the
    store whose file it is.
    """

    schema_name = models.CharField(_("Schema"), max_length=63)
    name = models.TextField(_("File"))
    first_seen_at = models.DateTimeField(_("Unreferenced since"))
    last_seen_at = models.DateTimeField(_("Last found unreferenced"))

    class Meta(TypedModelMeta):
        verbose_name = _("Unreferenced file")
        verbose_name_plural = _("Unreferenced files")
        constraints = [
            models.UniqueConstraint(
                fields=["schema_name", "name"], name="unreferenced_file_unique"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.schema_name}:{self.name}"


class MetaDataModel(models.Model):
    """
    Abstract model that adds private_metadata and metadata JSON fields.
    """

    private_metadata = JSONField(
        blank=True,
        default=dict,
        encoder=DjangoJSONEncoder,
        verbose_name=_("Private Metadata"),
    )
    metadata = JSONField(
        blank=True,
        default=dict,
        encoder=DjangoJSONEncoder,
        verbose_name=_("Metadata"),
    )

    class Meta(TypedModelMeta):
        indexes = [
            GinIndex(fields=["private_metadata"], name="%(class)s_p_meta_ix"),
            GinIndex(fields=["metadata"], name="%(class)s_meta_ix"),
        ]
        abstract = True

    def save(self, *args, **kwargs):
        if not self.private_metadata:
            self.private_metadata = {}
        if not self.metadata:
            self.metadata = {}
        super().save(*args, **kwargs)

    def store_value_in_metadata(self, items: dict):
        """Merge ``items`` into ``metadata`` with a set-based UPDATE.

        ``metadata`` is ONE jsonb column, so writing it back from this
        instance would replace the whole document — losing every key
        another transaction committed since the instance was loaded.
        Postgres' ``||`` merges server-side instead, against whatever
        the row holds at UPDATE time, so only the keys named here move.

        This is not theoretical: ``POST /api/v1/loyalty/redeem`` loads
        the order with a bare ``.get()`` — no ``select_for_update``, no
        surrounding atomic — validates, and only then writes. A Viva
        checkout session minted in that window appends
        ``viva_order_codes``, which is how the webhook later finds the
        order; clobbering it strands a PAID order as unmatched until the
        auto-cancel sweep cancels it.
        """
        if not items:
            return
        type(self)._base_manager.filter(pk=self.pk).update(
            metadata=JSONBConcat(
                F("metadata"),
                Value(items, JSONField(encoder=DjangoJSONEncoder)),
            )
        )
        # Keep the in-memory copy usable — callers go on to set more
        # keys on it (see ``src/order/checkout/service.py`` right after
        # ``redeem_points``). It reflects this write, not any concurrent
        # one; ``refresh_from_db`` if you need the row's full state.
        self.metadata.update(items)


class SoftDeleteMixin(models.Model):
    """
    Abstract model that adds soft delete functionality.

    Provides soft delete capability where records are marked as deleted
    rather than being removed from the database.
    """

    deleted_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_("Deleted At")
    )
    is_deleted = models.BooleanField(
        default=False, db_index=True, verbose_name=_("Is Deleted")
    )

    class Meta(TypedModelMeta):
        abstract = True

    def delete(
        self, using: object | None = None, keep_parents: bool = False
    ) -> tuple[int, dict[str, int]]:
        """
        Soft delete the instance by marking it as deleted.

        Uses update_fields for better performance instead of full model save.

        Args:
            using: Database alias to use
            keep_parents: Whether to keep parent records (unused in soft delete)

        Returns:
            Tuple of (count, {model_label: count}) to match Django's delete signature
        """
        self.deleted_at = timezone.now()
        self.is_deleted = True
        self.save(update_fields=["deleted_at", "is_deleted"])
        return (1, {self._meta.label: 1})

    def restore(self) -> None:
        """
        Restore a soft-deleted instance.

        Uses update_fields for better performance.
        """
        self.deleted_at = None
        self.is_deleted = False
        self.save(update_fields=["deleted_at", "is_deleted"])


class SoftDeleteQuerySet(SoftDeleteQuerySetMixin, models.QuerySet):
    """The soft-delete queryset of a model with no queryset of its own."""


class SoftDeleteManager(SoftDeleteManagerMixin, models.Manager):
    """Hides soft-deleted rows; ``all_with_deleted()`` and
    ``deleted_only()`` reach them (``core.mixins.soft_delete``)."""

    # The queryset ``models.Manager.get_queryset`` builds, as
    # ``Manager.from_queryset`` would set it.
    _queryset_class = SoftDeleteQuerySet


class SoftDeleteModel(SoftDeleteMixin, models.Model):
    class Meta(TypedModelMeta):
        abstract = True


class Translation(models.Model):
    """User-editable UI msgstr values backed by Postgres.

    Rosetta edits are mirrored into this table via the
    rosetta.signals.entry_changed receiver. On pod boot and on every
    cross-pod invalidation tick, core.rosetta_storage.apply_db_overlay
    reads from this table and overlays the values onto Django's
    in-memory gettext catalog, making the DB the durable source of
    truth for translations across deploys.

    Plural handling:
      - Singular entries use plural_index=0 and an empty msgid_plural.
      - Plural entries (from ngettext / msgid_plural in .po) use one row
        per plural form, with plural_index matching the msgstr[N] slot.

    Context-qualified msgids (pgettext) are stored as
    "<context>\\x04<msgid>" to match gettext's catalog key format, so
    no extra column is needed.
    """

    language_code = models.CharField(
        _("Language Code"),
        max_length=10,
    )
    msgid = models.TextField(_("Message ID"))
    msgid_plural = models.TextField(
        _("Plural Message ID"),
        blank=True,
        default="",
        help_text=_(
            "Empty for singular entries. Set for ngettext / msgid_plural "
            "entries; in that case each plural form has its own row "
            "identified by plural_index."
        ),
    )
    plural_index = models.PositiveSmallIntegerField(
        _("Plural Index"),
        default=0,
        help_text=_(
            "0 for singular entries or for the first plural form; 1, 2, ... "
            "for subsequent plural forms defined by the language's plural rule."
        ),
    )
    msgstr = models.TextField(_("Translation"), blank=True, default="")
    updated_at = models.DateTimeField(_("Updated At"), auto_now=True)

    class Meta(TypedModelMeta):
        verbose_name = _("Translation")
        verbose_name_plural = _("Translations")
        constraints = [
            models.UniqueConstraint(
                fields=["language_code", "msgid", "plural_index"],
                name="translation_lang_msgid_idx_uniq",
            ),
        ]
        indexes = [
            BTreeIndex(fields=["language_code"], name="translation_lang_ix"),
        ]
        ordering = ["language_code", "msgid", "plural_index"]

    def __str__(self) -> str:
        return f"[{self.language_code}] {self.msgid[:60]}"
