from collections.abc import Iterable
from typing import Any

from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Count, Max
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from django_stubs_ext.db.models.manager import RelatedManager
from parler.fields import TranslationsForeignKey
from parler.models import TranslatableModel, TranslatedFieldsModel

from blog.enum import BlogPostLevel
from blog.managers.post import BlogPostManager
from blog.models.series import BlogSeries
from blog.validators import validate_blog_slot_marker
from core.fields.image import ImageAndSvgField, ImageSizeModelMixin
from core.fields.rich_text import RichTextField
from core.models import (
    PublishableModel,
    SeoTranslationModel,
    TimeStampMixinModel,
    UUIDModel,
)
from core.utils.files import UniqueUploadTo
from core.utils.generators import SlugifyConfig, unique_slugify
from core.utils.html_text import visible_text
from core.utils.image_paths import image_to_media_path
from meili.models import IndexMixin
from search.transliteration import (
    greeklish_shadow,
    greeklish_shadow_alt,
    greeklish_variants,
)
lazy from blog.managers.comment import BlogCommentManager
lazy from blog.models.quiz import BlogQuizQuestion


class BlogPost(
    ImageSizeModelMixin,
    TranslatableModel,
    TimeStampMixinModel,
    PublishableModel,
    UUIDModel,
):
    id = models.BigAutoField(primary_key=True)
    slug = models.SlugField(_("Slug"), max_length=255, unique=True)
    image = ImageAndSvgField(
        _("Image"),
        upload_to=UniqueUploadTo("uploads/blog"),
        blank=True,
        null=True,
        width_field="image_width",
        height_field="image_height",
    )
    # The size a browser shows the image at (EXIF orientation applied),
    # measured by ``ImageAndSvgField``; null for an SVG.
    image_width = models.PositiveIntegerField(
        _("Width"), null=True, blank=True, editable=False
    )
    image_height = models.PositiveIntegerField(
        _("Height"), null=True, blank=True, editable=False
    )
    likes = models.ManyToManyField(
        "user.UserAccount",
        related_name="liked_blog_posts",
        blank=True,
        verbose_name=_("Likes"),
    )
    category = models.ForeignKey(
        "blog.BlogCategory",
        related_name="blog_posts",
        on_delete=models.SET_NULL,
        null=True,
        verbose_name=_("Category"),
    )
    tags = models.ManyToManyField(
        "blog.BlogTag",
        related_name="blog_posts",
        blank=True,
        verbose_name=_("Tags"),
    )
    author = models.ForeignKey(
        "blog.BlogAuthor",
        related_name="blog_posts",
        on_delete=models.SET_NULL,
        null=True,
        verbose_name=_("Author"),
    )
    featured = models.BooleanField(_("Featured"), default=False)
    level = models.PositiveSmallIntegerField(
        _("Level"), choices=BlogPostLevel.choices, null=True, blank=True
    )
    # The unique constraint's index leads with the series, so the foreign
    # key needs none of its own. Deleting a series takes its posts out of
    # it first (``blog.signals._leave_series``).
    series = models.ForeignKey(
        "blog.BlogSeries",
        related_name="posts",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        verbose_name=_("Series"),
    )
    series_position = models.PositiveIntegerField(
        _("Order in the series"),
        null=True,
        blank=True,
        help_text=_(
            "The lowest number is the first part. A post new to a series goes "
            "last. Change the order by dragging the posts on the series page."
        ),
    )
    view_count = models.PositiveBigIntegerField(_("View Count"), default=0)
    click_score = models.PositiveIntegerField(
        _("Click Score"),
        # db_default (not default): the DB-level DEFAULT survives the
        # migration, so old pods still INSERTing without this column
        # during the rollout window don't violate NOT NULL - the
        # checkout path writes product history rows on every sale.
        db_default=0,
        editable=False,
        help_text=(
            "Search click-through ranking signal - trailing-window click "
            "count refreshed by search.tasks.update_click_scores"
        ),
    )

    objects: BlogPostManager = BlogPostManager()

    comments: BlogCommentManager
    quiz_questions: RelatedManager[BlogQuizQuestion]
    translations: RelatedManager[BlogPostTranslation]
    #: Translated fields on ``BlogPostTranslation``.
    title: str
    subtitle: str
    body: str | None
    seo_title: str
    seo_description: str

    #: The order read from the row (``place_in_series``); a new post read none.
    _read_position: int | None = None

    class Meta(TypedModelMeta):
        verbose_name = _("Blog Post")
        verbose_name_plural = _("Blog Posts")
        ordering = ["-published_at"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *PublishableModel.Meta.indexes,
            BTreeIndex(fields=["view_count"], name="blog_post_view_count_ix"),
            BTreeIndex(fields=["featured"], name="blog_post_featured_ix"),
            BTreeIndex(fields=["category"], name="blog_post_category_ix"),
            BTreeIndex(fields=["author"], name="blog_post_author_ix"),
            BTreeIndex(fields=["slug"], name="blog_post_slug_ix"),
        ]
        constraints = [
            # Deferred: reordering a series swaps numbers row by row.
            models.UniqueConstraint(
                fields=["series", "series_position"],
                name="blog_post_series_position_uniq",
                deferrable=models.Deferrable.DEFERRED,
            ),
        ]

    def __str__(self):
        title = self.safe_translation_getter(
            "title", any_language=True
        ) or gettext("Untitled")
        author_name = (
            self.author.user.email if self.author else gettext("Unknown")
        )
        return gettext("%(title)s by %(author)s") % {
            "title": title,
            "author": author_name,
        }

    def refuse_publication_without_author_or_category(self) -> None:
        """A post goes live (or is scheduled) only with an author and a
        category: the storefront parses both as required on every post it
        lists, so one without either answers a 422 on the blog.

        Every publication saves the post (the admin form, the bulk action,
        the staff API, an AI app's draft later published), so this is the
        one place all of them go through. Deleting an author or a category
        sends its published posts back to draft first
        (``blog.signals._return_to_draft``), so no published post is left
        without either.
        """
        if not self.is_published:
            return
        missing = {
            field: ValidationError(message, code=f"{field}_required")
            for field, message, value in (
                (
                    "author",
                    _("A post needs an author before it is published."),
                    self.author_id,
                ),
                (
                    "category",
                    _("A post needs a category before it is published."),
                    self.category_id,
                ),
            )
            if value is None
        }
        if missing:
            raise ValidationError(missing)

    @classmethod
    def from_db(cls, *args: Any, **kwargs: Any) -> BlogPost:
        post = super().from_db(*args, **kwargs)
        post._note_place()
        return post

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: Any = None,
    ) -> None:
        if fields is not None:
            fields = frozenset(fields)
        super().refresh_from_db(
            using=using, fields=fields, from_queryset=from_queryset
        )
        if fields is None or fields & {"series", "series_position"}:
            self._note_place()

    def _note_place(self) -> None:
        """Remember the order this instance was read or saved with."""
        self._read_position = self.__dict__.get("series_position")

    @staticmethod
    def lock_series_of(pk: object, *joining: int) -> None:
        """Lock the series the post *pk* is in, and those it is *joining*.

        Called before the post itself is locked, by whoever will save it: the
        series' page saves the series and then its posts, and
        :meth:`place_in_series` locks the series of the post it saves. Taken
        the other way round, two saves at once would wait for each other."""
        series = (
            BlogPost.objects.filter(pk=pk, series__isnull=False)
            .order_by()
            .values("series_id")
        )
        list(
            BlogSeries.objects.select_for_update()
            .filter(models.Q(pk__in=series) | models.Q(pk__in=joining))
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    def place_in_series(self) -> None:
        """A post in a series has a place in it; a post outside one has none.

        An order given anew is kept. Otherwise the post keeps the order it
        has in the series now, which the series page may have changed since
        this instance was read, and a post new to the series goes last. The
        series row is locked, so two posts placed at once see each other."""
        if self.series_id is None:
            self.series_position = None
            return
        with transaction.atomic():
            BlogSeries.objects.select_for_update().filter(
                pk=self.series_id
            ).first()
            if self.series_position == self._read_position:
                self.series_position = (
                    BlogPost.objects.filter(
                        pk=self.pk, series_id=self.series_id
                    )
                    .values_list("series_position", flat=True)
                    .first()
                )
            if self.series_position is None:
                last = BlogPost.objects.filter(
                    series_id=self.series_id
                ).aggregate(last=Max("series_position"))["last"]
                self.series_position = (last or 0) + 1

    def clean(self) -> None:
        super().clean()
        # Before the constraints are checked: the form's empty place is
        # filled here, and a cleared series clears it.
        self.place_in_series()

    def save(self, *args, **kwargs):
        self.refuse_publication_without_author_or_category()
        if not self.slug:
            config = SlugifyConfig(
                instance=self,
            )
            self.slug = unique_slugify(config)
        fields = kwargs.get("update_fields")
        with transaction.atomic():
            if fields is None or {"series", "series_position"} & set(fields):
                self.place_in_series()
            super().save(*args, **kwargs)
        self._note_place()

    @property
    def storefront_path(self) -> str:
        """The post page's path on the storefront, without a locale
        prefix — ``core.utils.tenant_urls`` adds the host and prefix."""
        return f"/blog/post/{self.id}/{self.slug}"

    @property
    def main_image_path(self) -> str:
        return image_to_media_path(self.image)

    @property
    def likes_count(self) -> int:
        """Return likes count from annotation or query database."""
        # Check __dict__ first to avoid recursion with property
        if "likes_count" in self.__dict__:
            return self.__dict__["likes_count"]
        return self.likes.count()

    @likes_count.setter
    def likes_count(self, value: int) -> None:
        """Allow Django to set the annotated value."""
        self.__dict__["likes_count"] = value

    @property
    def comments_count(self) -> int:
        """Return comments count from annotation or query database."""
        # Check __dict__ first to avoid recursion with property
        if "comments_count" in self.__dict__:
            return self.__dict__["comments_count"]
        return self.comments.reachable().count()

    @comments_count.setter
    def comments_count(self, value: int) -> None:
        """Allow Django to set the annotated value."""
        self.__dict__["comments_count"] = value

    @property
    def tags_count(self) -> int:
        """Return tags count from annotation or query database."""
        # Check __dict__ first to avoid recursion with property
        if "tags_count" in self.__dict__:
            return self.__dict__["tags_count"]
        return self.tags.filter(active=True).count()

    @tags_count.setter
    def tags_count(self, value: int) -> None:
        """Allow Django to set the annotated value."""
        self.__dict__["tags_count"] = value


# parler's ``save_base`` takes ``using`` where Django's takes ``force_insert``.
# Django calls it by keyword.
class BlogPostTranslation(  # ty: ignore[incompatible-method-override]
    TranslatedFieldsModel, SeoTranslationModel, IndexMixin
):
    master = TranslationsForeignKey(
        "blog.BlogPost",
        on_delete=models.CASCADE,
        related_name="translations",
        null=True,
    )
    title = models.CharField(_("Title"), max_length=255, blank=True, default="")
    subtitle = models.CharField(
        _("Subtitle"), max_length=255, blank=True, default=""
    )
    body = RichTextField(
        _("Body"),
        blank=True,
        null=True,
        validators=[validate_blog_slot_marker],
    )

    class Meta:
        app_label = "blog"
        db_table = "blog_blogpost_translation"
        unique_together = ("language_code", "master")
        verbose_name = _("Blog Post Translation")
        verbose_name_plural = _("Blog Post Translations")

    @classmethod
    def get_meilisearch_queryset(cls):
        """Return optimized queryset for bulk indexing."""
        return cls.objects.select_related("master").annotate(
            _likes_count=Count("master__likes", distinct=True)
        )

    class MeiliMeta(IndexMixin.MeiliMeta):
        # Exactly the fields ``search.views.blog`` filters on (equality only;
        # the blog search has no facets and no range filter). Everything
        # else stays a document field through its searchable or
        # displayed entry.
        filterable_fields = (
            "language_code",
            "is_published",
        )
        facet_search = False
        # ``*_greeklish_variants`` bags exist only for the SHORT fields
        # (title/subtitle) — expanding every body word would bloat the
        # index and pollute ranking for no realistic recall gain.
        searchable_fields = (
            "master_id",
            "title",
            "title_greeklish",
            "title_greeklish_alt",
            "title_greeklish_variants",
            "subtitle",
            "subtitle_greeklish",
            "subtitle_greeklish_alt",
            "subtitle_greeklish_variants",
            "body",
            "body_greeklish",
            "body_greeklish_alt",
        )
        displayed_fields = (
            "id",
            "master_id",
            "title",
            "subtitle",
            "body",
            "language_code",
            "likes_count",
            "view_count",
            "created_at",
            "category",
            "category_name",
            "is_published",
        )
        sortable_fields = (
            "likes_count",
            "view_count",
            "created_at",
        )
        # click_score is the search click-through signal refreshed by
        # search.tasks.update_click_scores - demonstrated reader
        # preference breaks relevance ties.
        ranking_rules = [
            "words",
            "typo",
            "proximity",
            "attribute",
            "sort",
            "exactness",
            "click_score:desc",
        ]
        synonyms = {
            # English synonyms
            "blog": ["article", "post"],
            "article": ["blog", "post"],
            "post": ["blog", "article"],
            "tutorial": ["guide", "how-to"],
            "guide": ["tutorial", "how-to"],
            "how-to": ["tutorial", "guide"],
            "review": ["analysis", "evaluation"],
            "analysis": ["review", "evaluation"],
            # Greek synonyms
            "άρθρο": ["blog", "ανάρτηση"],
            "ανάρτηση": ["άρθρο", "blog"],
            "οδηγός": ["tutorial", "εγχειρίδιο"],
            "εγχειρίδιο": ["οδηγός", "tutorial"],
            "αξιολόγηση": ["κριτική", "ανάλυση"],
            "κριτική": ["αξιολόγηση", "ανάλυση"],
            "υπερθέρμανση": ["καίει", "καίγεται"],
            "καίει": ["καίγεται", "υπερθέρμανση"],
            "καίγεται": ["καίει", "υπερθέρμανση"],
        }
        typo_tolerance = {
            "enabled": True,
            "minWordSizeForTypos": {"oneTypo": 4, "twoTypos": 8},
            "disableOnWords": ["specific"],
            "disableOnAttributes": ["id"],
        }
        faceting = {"maxValuesPerFacet": 100}
        # Same ceiling as the product index (see its comment): the blog
        # search pages with limit/offset like the product search, and no
        # store has anywhere near 20000 posts.
        pagination = {"maxTotalHits": 20_000}
        search_cutoff_ms = 1500

    @classmethod
    def get_additional_meili_fields(cls):
        return {
            "master_id": lambda obj: obj.master_id,
            "title_greeklish": lambda obj: greeklish_shadow(obj.title),
            "title_greeklish_alt": lambda obj: greeklish_shadow_alt(obj.title),
            "title_greeklish_variants": lambda obj: greeklish_variants(
                obj.title
            ),
            "subtitle_greeklish": lambda obj: greeklish_shadow(obj.subtitle),
            "subtitle_greeklish_alt": lambda obj: greeklish_shadow_alt(
                obj.subtitle
            ),
            "subtitle_greeklish_variants": lambda obj: greeklish_variants(
                obj.subtitle
            ),
            # The body is HTML: the index holds the words a reader sees,
            # never the tag and attribute text around them.
            "body": lambda obj: visible_text(obj.body),
            "body_greeklish": lambda obj: greeklish_shadow(
                visible_text(obj.body)
            ),
            "body_greeklish_alt": lambda obj: greeklish_shadow_alt(
                visible_text(obj.body)
            ),
            "likes_count": lambda obj: (
                getattr(obj, "_likes_count", 0) or obj.master.likes_count
            ),
            "view_count": lambda obj: obj.master.view_count,
            "click_score": lambda obj: obj.master.click_score,
            "created_at": lambda obj: (
                obj.master.created_at.isoformat()
                if obj.master.created_at
                else None
            ),
            "category": lambda obj: obj.master.category_id,
            "category_name": lambda obj: (
                obj.master.category.safe_translation_getter(
                    "name", any_language=True
                )
                if obj.master.category
                else None
            ),
            "is_published": lambda obj: obj.master.is_published,
        }

    @classmethod
    def get_search_result_queryset(cls):
        """Optimized queryset for hydrating Meilisearch blog hits.

        `src/meili/querysets.py::_enrich_results` looks this classmethod up
        with `getattr` and falls back to the plain manager when a model
        does not define it. `ProductTranslation` had one; this did not,
        so every blog hit paid a query for `obj.master` in
        `get_slug` and again in `get_main_image_path`. Defining it here
        puts the two indexed models on the same footing.
        """
        return cls.objects.select_related("master")

    def meili_filter(self) -> bool:
        """
        Determine if this translation should be indexed.

        Only index translations of live articles: a post dated in the
        future is indexed when its date passes (``core.publication``), so
        search never shows it early.
        """
        if not self.master_id:
            return False
        try:
            return self.master and self.master.is_live
        except BlogPost.DoesNotExist:
            return False

    def __str__(self):
        title = self.title or gettext("Untitled")
        return f"{title} ({self.language_code})"
