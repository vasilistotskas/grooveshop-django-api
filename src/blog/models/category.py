from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from mptt.fields import TreeForeignKey
from mptt.models import MPTTModel
from parler.models import TranslatableModel, TranslatedFields

from blog.managers.category import BlogCategoryManager
from blog.models.post import BlogPost
from core.fields.image import ImageAndSvgField, ImageSizeModelMixin
from core.fields.rich_text import RichTextField
from core.models import (
    SeoTranslationModel,
    SortableModel,
    TimeStampMixinModel,
    UUIDModel,
)
from core.utils.generators import SlugifyConfig, unique_slugify
from core.utils.image_paths import image_to_media_path


def _seo_fields_for_existing_table() -> dict[str, models.Field]:
    """``SeoTranslationModel``'s fields with a ``db_default``.

    They are NOT NULL, and these columns join a table the release still
    serving during a deploy inserts into without them: ``default=""``
    alone is dropped right after ``ADD COLUMN`` (``docs/migrations.md``).
    """
    fields = SeoTranslationModel.translated_fields()
    for field in fields.values():
        field.db_default = ""
    return fields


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
        upload_to="uploads/blog/",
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
            null=True,
            help_text=_(
                "Text shown above the category's posts. The short "
                "description stays as it is: the places that list the "
                "category still show it."
            ),
        ),
        footer_text=RichTextField(
            _("Footer text"),
            blank=True,
            null=True,
            help_text=_(
                "Text shown below the category's posts, such as tips or "
                "frequently asked questions. The intro text stays above "
                "the posts."
            ),
        ),
        **_seo_fields_for_existing_table(),
    )

    objects: BlogCategoryManager = BlogCategoryManager()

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
            self._full_path = " / ".join(
                [
                    k.safe_translation_getter("name", any_language=True)
                    or gettext("Unnamed")
                    for k in self.get_ancestors(include_self=True)
                ]
            )
        return self._full_path

    def save(self, *args, **kwargs):
        if not self.slug:
            config = SlugifyConfig(instance=self, title_field="name")
            self.slug = unique_slugify(config)
        super().save(*args, **kwargs)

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
