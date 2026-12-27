from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from mptt.fields import TreeForeignKey
from mptt.models import MPTTModel
from parler.models import TranslatedFields

from blog.managers.category import BlogCategoryManager
from blog.models.post import BlogPost
from core.fields.image import ImageAndSvgField, ImageSizeModelMixin
from core.fields.rich_text import RichTextField
from core.models import (
    SeoTranslationModel,
    SortableModel,
    TimeStampMixinModel,
    TranslatableModel,
    UUIDModel,
)
from core.utils.files import UniqueUploadTo
from core.utils.generators import SlugifyConfig, unique_slugify
from core.utils.image_paths import image_to_media_path
lazy from blog.managers.post import BlogPostManager


class BlogCategory(
    ImageSizeModelMixin,
    TranslatableModel,
    TimeStampMixinModel,
    SortableModel,
    UUIDModel,
    MPTTModel,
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
    # One of the page builder's icons, by the name the storefront saves
    # (``i-fa6-solid-robot``): the list is the store's catalogue, checked
    # where the field is written (``blog.icons``). ``db_default``: the
    # release still serving during a deploy inserts without it.
    icon = models.CharField(
        _("Icon"),
        max_length=100,
        blank=True,
        default="",
        db_default="",
        help_text=_("The category's icon, one of the page builder's icons."),
    )
    parent = TreeForeignKey(
        "self",
        blank=True,
        null=True,
        related_name="children",
        on_delete=models.CASCADE,
        verbose_name=_("Parent"),
    )
    translations = TranslatedFields(
        name=models.CharField(_("Name"), max_length=50, blank=True, null=True),
        description=models.TextField(_("Description"), blank=True, null=True),
        intro_text=RichTextField(
            _("Intro text"),
            blank=True,
            default="",
            db_default="",
            help_text=_(
                "Text shown above the category's posts. The short "
                "description stays as it is: the places that list the "
                "category still show it."
            ),
        ),
        footer_text=RichTextField(
            _("Footer text"),
            blank=True,
            default="",
            db_default="",
            help_text=_(
                "Text shown below the category's posts, such as tips or "
                "frequently asked questions. The intro text stays above "
                "the posts."
            ),
        ),
        **SeoTranslationModel.translated_fields(),
    )

    objects: BlogCategoryManager = BlogCategoryManager()

    #: The default manager of ``BlogPost``, narrowed to this row's posts.
    blog_posts: BlogPostManager

    class Meta(TypedModelMeta):
        verbose_name = _("Blog Category")
        verbose_name_plural = _("Blog Categories")
        ordering = ["sort_order"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *SortableModel.Meta.indexes,
            BTreeIndex(fields=["slug"], name="blog_category_slug_ix"),
            BTreeIndex(fields=["parent"], name="blog_category_parent_ix"),
        ]

    class MPTTMeta:
        order_insertion_by = ["sort_order"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sub_categories_list = None

    def __str__(self):
        if not hasattr(self, "_full_path"):
            # Up the parents, which a deleted category still names: its place
            # in the tree, that ``get_ancestors`` reads, is another's by then.
            path: list[str] = []
            category: BlogCategory | None = self
            while category is not None:
                path.append(
                    category.safe_translation_getter("name", any_language=True)
                    or gettext("Unnamed")
                )
                category = category.parent
            self._full_path = " / ".join(reversed(path))
        return self._full_path

    def save(self, *args, **kwargs):
        if not self.slug:
            config = SlugifyConfig(instance=self, title_field="name")
            self.slug = unique_slugify(config)
        super().save(*args, **kwargs)

    @property
    def storefront_path(self) -> str:
        """The category page's path on the storefront, without a locale
        prefix — ``core.utils.tenant_urls`` adds the host and prefix."""
        return f"/blog/category/{self.id}/{self.slug}"

    def get_ordering_queryset(self):
        return BlogCategory.objects.filter(parent=self.parent).get_descendants(
            include_self=True
        )

    @property
    def recursive_post_count(self) -> int:
        return BlogPost.objects.filter(
            category__in=self.get_descendants(include_self=True)
        ).count()

    @property
    def main_image_path(self) -> str:
        return image_to_media_path(self.image)

    @property
    def post_count(self):
        return self.blog_posts.count()
