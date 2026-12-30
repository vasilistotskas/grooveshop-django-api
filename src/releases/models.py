"""Public-schema models for live releases and bilingual What's New entries."""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatedFields

from core.models import TimeStampMixinModel, TranslatableModel
from releases.enum import (
    STORE_FEATURE_CHOICES,
    Area,
    Audience,
    Environment,
    Kind,
    Service,
)
from releases.managers import ReleaseManager, WhatsNewEntryManager


class Release(TimeStampMixinModel):
    """A service tag currently (or previously) live in an environment."""

    environment = models.CharField(
        _("Environment"),
        max_length=16,
        choices=Environment.choices,
    )
    service = models.CharField(
        _("Service"),
        max_length=32,
        choices=Service.choices,
    )
    tag = models.CharField(_("Tag"), max_length=64)
    notes = models.TextField(_("Notes"), blank=True, default="")
    live_since = models.DateTimeField(_("Live Since"))

    objects: ReleaseManager = ReleaseManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Release")
        verbose_name_plural = _("Releases")
        ordering = ["-live_since"]
        constraints = [
            models.UniqueConstraint(
                fields=["environment", "service", "tag"],
                name="releases_release_env_service_tag_uniq",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
        ]

    def __str__(self) -> str:
        return f"{self.service} {self.tag} ({self.environment})"


class WhatsNewEntry(TranslatableModel, TimeStampMixinModel):
    """A bilingual What's New entry synced from committed YAML files.

    ``feature`` uses ``""`` (never ``NULL``) when an entry applies to every
    store, following the project's no-nullable-string-fields convention
    (``tests/unit/core/test_nullable_string_fields.py``). Ingest maps JSON
    ``null`` to ``""``.
    """

    environment = models.CharField(
        _("Environment"),
        max_length=16,
        choices=Environment.choices,
    )
    entry_id = models.CharField(_("Entry ID"), max_length=160)
    kind = models.CharField(
        _("Kind"),
        max_length=16,
        choices=Kind.choices,
    )
    area = models.CharField(
        _("Area"),
        max_length=32,
        choices=Area.choices,
    )
    audience = models.CharField(
        _("Audience"),
        max_length=16,
        choices=Audience.choices,
    )
    feature = models.CharField(
        _("Feature"),
        max_length=64,
        choices=STORE_FEATURE_CHOICES,
        blank=True,
        default="",
    )
    guide = models.CharField(
        _("Guide"),
        max_length=255,
        blank=True,
        default="",
    )
    release = models.ForeignKey(
        Release,
        on_delete=models.PROTECT,
        related_name="entries",
        verbose_name=_("Release"),
    )
    published_at = models.DateTimeField(_("Published At"))
    withdrawn_at = models.DateTimeField(
        _("Withdrawn At"),
        null=True,
        blank=True,
    )
    translations = TranslatedFields(
        title=models.CharField(_("Title"), max_length=80),
        body=models.TextField(_("Body"), max_length=280),
    )

    objects: WhatsNewEntryManager = WhatsNewEntryManager()
    #: Translated fields.
    title: str
    body: str

    class Meta(TypedModelMeta):
        verbose_name = _("What's New Entry")
        verbose_name_plural = _("What's New Entries")
        ordering = ["-published_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["environment", "entry_id"],
                name="releases_entry_env_entry_id_uniq",
            ),
        ]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            models.Index(
                fields=["environment", "withdrawn_at", "published_at"],
                name="releases_entry_env_wd_pub_ix",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.entry_id} ({self.environment})"
