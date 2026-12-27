from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import cached_property
from typing import Self

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from parler.fields import TranslationsForeignKey
from parler.models import TranslatedFieldsModel

from core.fields.rich_text import RichTextField
from core.managers import (
    TranslatableOptimizedManager,
    TranslatableOptimizedQuerySet,
)
from core.models import (
    PublishableModel,
    SeoTranslationModel,
    TimeStampMixinModel,
    TranslatableModel,
    UUIDModel,
)
from core.utils.html_text import visible_text
from meili.models import IndexMixin
from page_config import legal_disclosures
from page_config.legal_guard import body_error, publication_error, rename_error
from search.transliteration import (
    greeklish_shadow,
    greeklish_shadow_alt,
    greeklish_variants,
)


class PublishedTranslatableQuerySet(TranslatableOptimizedQuerySet):
    """``published()`` for a translatable ``PublishableModel``.

    Mirrors ``core.models.PublishedQuerySet.published()`` — the base
    ``PublishableManager`` isn't parler-aware, so a translatable
    publishable model needs its own manager stack (matching
    ``blog.managers.post.BlogPostManager``) to keep ``.published()`` and
    ``.with_translations()`` composable.
    """

    def published(self) -> Self:
        now = timezone.now()
        return self.filter(
            Q(published_at__lte=now, is_published=True)
            | Q(published_at__isnull=True, is_published=True)
        )


class ContentPageQuerySet(PublishedTranslatableQuerySet):
    """Optimized QuerySet for ContentPage."""

    def for_list(self) -> Self:
        return self.with_translations()

    def for_detail(self) -> Self:
        return self.for_list()


class ContentPageManager(TranslatableOptimizedManager):
    queryset_class = ContentPageQuerySet

    def get_queryset(self) -> ContentPageQuerySet:
        return ContentPageQuerySet(self.model, using=self._db)

    def for_list(self) -> ContentPageQuerySet:
        return self.get_queryset().for_list()

    def for_detail(self) -> ContentPageQuerySet:
        return self.get_queryset().for_detail()

    def published(self) -> ContentPageQuerySet:
        return self.get_queryset().published()


class ContentPage(
    TranslatableModel,
    TimeStampMixinModel,
    PublishableModel,
    UUIDModel,
):
    """Merchant-editable, translatable content page.

    Covers store-policy pages a merchant owns end-to-end (return
    policy, terms, privacy, FAQ, about, shipping info) — a plain
    slug + rich-text body, unlike a page-builder document (sections
    and blocks, for structured pages like the homepage).
    """

    slug = models.SlugField(_("Slug"), max_length=255, unique=True)
    # Which platform legal-text revision this page is known to include
    # (``page_config.legal_documents.LEGAL_TEXT_UPDATES``). Set by the
    # seed and by a rollout that rewrote untouched text, or by the
    # merchant marking an update reviewed; NULL is a page nobody has
    # reconciled, which the admin flags. Not editable: it records what
    # happened to the text, not a setting.
    legal_text_revision = models.PositiveSmallIntegerField(
        _("Platform legal text revision"),
        null=True,
        blank=True,
        editable=False,
    )

    objects: ContentPageManager = ContentPageManager()
    translations: RelatedManager[ContentPageTranslation]
    #: The texts in the current language, translated fields.
    title: str
    body: str

    class Meta(TypedModelMeta):
        verbose_name = _("Content Page")
        verbose_name_plural = _("Content Pages")
        ordering = ["slug"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *PublishableModel.Meta.indexes,
        ]

    def __str__(self) -> str:
        title = self.safe_translation_getter("title", any_language=True)
        return title or self.slug

    @cached_property
    def served_texts(self) -> dict[str, LegalText]:
        """The page's title and body in each of its languages, as a shopper
        reads them (``served_text``), read once per instance: the content
        page's response serves each body, names the languages whose body is
        a text (``LegalText.is_text``) and, for a checkout legal page,
        carries the hash of each of those (``ContentPageSerializer`` and
        ``ContentPageDetailSerializer``)."""
        return {
            translation.language_code: served_text(translation)
            for translation in self.translations.all()
        }

    def clean(self) -> None:
        # A legal page stays published at its slug (page_config.legal_guard).
        super().clean()
        saved_slug = (
            ContentPage.objects.filter(pk=self.pk)
            .values_list("slug", flat=True)
            .first()
            if self.pk
            else None
        )
        renamed = rename_error(saved_slug, self.slug)
        if renamed:
            raise ValidationError(
                {"slug": ValidationError(renamed.message, code=renamed.code)}
            )
        refused = publication_error(
            self.slug,
            is_published=self.is_published,
            published_at=self.published_at,
        )
        if refused:
            field = (
                "is_published"
                if refused.code == "legal_page_unpublished"
                else "published_at"
            )
            raise ValidationError(
                {field: ValidationError(refused.message, code=refused.code)}
            )


# Suppression is a stubs artefact, not a real override conflict: the two
# bases declare ``save_base`` with signatures that django-stubs types
# differently, and ty reports the pair rather than a mismatch in the code
# written here (same as ``product.ProductTranslation``).
class ContentPageTranslation(  # ty: ignore[incompatible-method-override]
    TranslatedFieldsModel, SeoTranslationModel, IndexMixin
):
    master = TranslationsForeignKey(
        "page_config.ContentPage",
        on_delete=models.CASCADE,
        related_name="translations",
        null=True,
    )
    title = models.CharField(_("Title"), max_length=255, blank=True, default="")
    body = RichTextField(_("Body"), blank=True, null=True)

    class Meta:
        app_label = "page_config"
        db_table = "page_config_contentpage_translation"
        unique_together = ("language_code", "master")
        verbose_name = _("Content Page Translation")
        verbose_name_plural = _("Content Page Translations")

    class MeiliMeta(IndexMixin.MeiliMeta):
        displayed_fields = ("id", "slug", "title", "body", "language_code")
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
    def get_meilisearch_queryset(cls):
        return cls.objects.select_related("master")

    @classmethod
    def get_additional_meili_fields(cls):
        return {
            "slug": lambda obj: obj.master.slug,
            "title_greeklish": lambda obj: greeklish_shadow(obj.title),
            "title_greeklish_alt": lambda obj: greeklish_shadow_alt(obj.title),
            "title_greeklish_variants": lambda obj: greeklish_variants(
                obj.title
            ),
            "body": lambda obj: visible_text(obj.body) or "",
            "body_greeklish": lambda obj: greeklish_shadow(
                visible_text(obj.body)
            ),
            "body_greeklish_alt": lambda obj: greeklish_shadow_alt(
                visible_text(obj.body)
            ),
        }

    def meili_filter(self) -> bool:
        try:
            master = self.master
        except ContentPage.DoesNotExist:
            return False
        if master is None or not master.is_live:
            return False
        return bool(
            (self.title or "").strip()
            or (visible_text(self.body) or "").strip()
        )

    def __str__(self) -> str:
        title = self.title or gettext("Untitled")
        return f"{title} ({self.language_code})"

    def clean(self) -> None:
        # A legal page keeps a body in every served language
        # (page_config.legal_guard).
        super().clean()
        if self.master_id is None:
            return
        refused = body_error(self.master.slug, self.language_code, self.body)
        if refused:
            raise ValidationError(
                {"body": ValidationError(refused.message, code=refused.code)}
            )


class LegalDocumentUnavailableError(Exception):
    """A legal page cannot be accepted in a language: it is unpublished,
    missing, or has no body there.

    The storefront shows that page in another language, the store's
    default first, or 404s it when no language has a text. Either way the
    buyer read no text in the order's language, so nothing can record one
    as accepted.
    """

    def __init__(self, slug: str, language_code: str):
        self.slug = slug
        self.language_code = language_code
        super().__init__(
            f"Legal page {slug!r} has no published text in {language_code!r}"
        )


def legal_text_hash(title: str, body: str) -> str:
    """SHA-256 of a legal text's title and body.

    Encoded as a JSON pair, so no other title and body produce the same
    input (a separator character could move between the two).
    """
    payload = json.dumps([title, body], ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class LegalText:
    """A page's title and body in one language, as a shopper reads it."""

    title: str
    body: str

    @property
    def is_text(self) -> bool:
        """Whether the body shows something (``legal_disclosures.is_text``):
        one that does not is no text in its language, so it has no version
        to accept and the page is not written in that language."""
        return legal_disclosures.is_text(self.body)

    @property
    def content_hash(self) -> str:
        """The version of the text: the ``LegalDocumentVersion`` an
        acceptance of it records has this ``content_hash``."""
        return legal_text_hash(self.title, self.body)


def served_text(translation: ContentPageTranslation) -> LegalText:
    """*translation*'s title and body as the shopper reads it
    (``legal_disclosures.served_body``), whether or not the body shows
    anything (``LegalText.is_text``).

    Its generated blocks are filled in with the bound store's facts of
    now (``legal_disclosures``), so a store that switches a service on
    serves, and makes the next acceptance record, a new version. The one
    reading of a page's text that the content page's response and an
    order's acceptance share, so the hash a shopper is served is the hash
    checkout compares (``OrderLegalAcceptanceService.accept``).
    """
    return LegalText(
        title=translation.title,
        body=legal_disclosures.served_body(
            translation.body, language=translation.language_code
        ),
    )


def served_content_page_versions() -> dict[str, str]:
    """The ``"<slug>:<language_code>" -> content_hash`` map of every
    published content page translation in the current schema whose served
    text shows something (``LegalText.is_text``).

    Reads the same ``ContentPage.objects.published()`` queryset and
    ``served_text`` rendering as ``LegalDocumentVersion.objects.in_force``,
    so a Django release that changes a generated block changes this map
    even when no database row was written.
    """
    versions: dict[str, str] = {}
    pages = ContentPage.objects.published().with_translations().order_by("slug")
    for page in pages:
        for translation in sorted(
            page.translations.all(), key=lambda row: row.language_code
        ):
            text = served_text(translation)
            if text.is_text:
                versions[f"{page.slug}:{translation.language_code}"] = (
                    text.content_hash
                )
    return versions


class LegalDocumentVersionManager(models.Manager["LegalDocumentVersion"]):
    def in_force(self, slug: str, language_code: str) -> LegalDocumentVersion:
        """The text of legal page *slug* a shopper reads in
        *language_code* now, as a version row.

        Exactly that language, the one the order is placed in: no
        fallback to another one, although the storefront's legal routes
        show the store's default language when this one has no text (an
        order in a language its texts lack is refused, never recorded
        under a text in another language). Only while the page is
        published as the storefront shows it (``published()``: a page
        scheduled for later is hidden). The row is created the first
        time a text is accepted and reused while the text stays the
        same; an edit to the page makes the next acceptance a new
        version.
        """
        translation = (
            ContentPageTranslation.objects.select_related("master")
            .filter(
                master__in=ContentPage.objects.published(),
                master__slug=slug,
                language_code=language_code,
            )
            .first()
        )
        if (
            translation is None
            or not (text := served_text(translation)).is_text
        ):
            raise LegalDocumentUnavailableError(slug, language_code)
        version, _created = self.get_or_create(
            page=translation.master,
            language_code=language_code,
            content_hash=text.content_hash,
            defaults={"title": text.title, "body": text.body},
        )
        return version


class LegalDocumentVersion(models.Model):
    """The exact text of a legal page in one language, as it was accepted.

    Never edited: a merchant may rewrite the page at any time, so what an
    order was placed under is a snapshot of the title and body, keyed by
    their SHA-256. One row per distinct text, shared by every acceptance
    of it. The page is protected while versions of it exist, so the
    record of what shoppers accepted cannot be deleted with it.
    """

    page = models.ForeignKey(
        ContentPage,
        on_delete=models.PROTECT,
        related_name="versions",
        verbose_name=_("Page"),
    )
    language_code = models.CharField(_("Language"), max_length=15)
    title = models.CharField(_("Title"), max_length=255, blank=True)
    body = models.TextField(_("Body"))
    content_hash = models.CharField(
        _("Content hash"),
        max_length=64,
        help_text=_("SHA-256 of the title and body, as accepted."),
    )
    created_at = models.DateTimeField(_("First accepted at"), auto_now_add=True)

    objects: LegalDocumentVersionManager = LegalDocumentVersionManager()

    class Meta(TypedModelMeta):
        verbose_name = _("Legal document version")
        verbose_name_plural = _("Legal document versions")
        ordering = ["page", "language_code", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["page", "language_code", "content_hash"],
                name="legal_document_version_unique_text",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.page.slug} ({self.language_code}) {self.content_hash[:12]}"
        )
