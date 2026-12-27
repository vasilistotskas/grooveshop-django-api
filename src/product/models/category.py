from django.contrib.postgres.indexes import BTreeIndex
from django.db import models
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from mptt.fields import TreeForeignKey
from mptt.models import MPTTModel
from parler.models import TranslatableModel, TranslatedFields

from core.fields.rich_text import RichTextField
from core.models import (
    SeoTranslationModel,
    SortableModel,
    TimeStampMixinModel,
    UUIDModel,
)
from core.utils.generators import SlugifyConfig, unique_slugify
from product.managers.category import CategoryManager
from product.models.category_image import ProductCategoryImage


class ProductCategory(
    TranslatableModel,
    SortableModel,
    MPTTModel,
    UUIDModel,
    TimeStampMixinModel,
):
    id = models.BigAutoField(primary_key=True)
    slug = models.SlugField(_("Slug"), max_length=255, unique=True)
    active = models.BooleanField(_("Active"), default=True)
    parent = TreeForeignKey(
        "self",
        blank=True,
        null=True,
        related_name="children",
        on_delete=models.CASCADE,
        verbose_name=_("Parent"),
    )
    translations = TranslatedFields(
        name=models.CharField(_("Name"), max_length=255, blank=True, null=True),
        description=RichTextField(_("Description"), blank=True, null=True),
        footer_text=RichTextField(
            _("Footer text"),
            blank=True,
            null=True,
            help_text=_(
                "Text shown below the category's products, such as buying "
                "tips or frequently asked questions. The description stays "
                "above the products."
            ),
        ),
        **SeoTranslationModel.translated_fields(),
    )

    objects: CategoryManager = CategoryManager()
    #: Translated fields.
    name: str | None
    footer_text: str | None
    #: The depth in the tree (django-mptt).
    level: int

    class Meta(TypedModelMeta):
        verbose_name = _("Product Category")
        verbose_name_plural = _("Product Categories")
        ordering = ["sort_order"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *SortableModel.Meta.indexes,
            BTreeIndex(fields=["slug"], name="product_category_slug_ix"),
            BTreeIndex(fields=["parent"], name="product_category_parent_ix"),
        ]

    class MPTTMeta:
        order_insertion_by = ["sort_order"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sub_categories_list = None

    def __str__(self):
        return self.safe_translation_getter("name") or ""

    def save(self, *args, **kwargs):
        if not self.slug:
            config = SlugifyConfig(instance=self, title_field="name")
            self.slug = unique_slugify(config)
        super().save(*args, **kwargs)

    @property
    def storefront_path(self) -> str:
        """The category page's path on the storefront, without a locale
        prefix — ``core.utils.tenant_urls`` adds the host and prefix."""
        return f"/products/category/{self.id}/{self.slug}"

    def get_ordering_queryset(self):
        # SortableModel orders items WITHIN a scope; for a tree that scope is
        # the direct siblings (same parent). Spanning descendants too made
        # move_up/move_down and SortableModel.delete() renumber unrelated
        # subtree nodes, corrupting sort_order (G0310).
        return ProductCategory.objects.filter(parent=self.parent)

    @property
    def recursive_product_count(self) -> int:
        """Active products of this category and all its descendants.

        Reads the ``CategoryQuerySet.with_recursive_product_count``
        annotation that ``for_list()`` supplies; a bare instance computes
        the same value through that queryset, so there is one definition.
        """
        if "_recursive_product_count" in self.__dict__:
            return self.__dict__["_recursive_product_count"]
        return (
            type(self)
            .objects.filter(pk=self.pk)
            .with_recursive_product_count()
            .values_list("_recursive_product_count", flat=True)
            .get()
        )

    @property
    def main_image(self):
        # Use the prefetched main image when the queryset supplied one
        # (CategoryQuerySet.with_main_image, mirroring Product) — without
        # it, serializing a category LIST costs one query per row.
        prefetched = getattr(self, "_prefetched_main_images", None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return ProductCategoryImage.get_main_image(self)

    @property
    def main_image_path(self) -> str:
        main_img = self.main_image
        return main_img.image_path if main_img else ""

    @property
    def main_image_alt(self) -> str:
        """The MAIN image's alt text in the active language.

        Empty without a main image or without alt text: the category's
        name is shown beside the image, so a generated alt would only
        repeat it. Same language rule as ``ProductImageSerializer``.
        """
        main_img = self.main_image
        if main_img is None:
            return ""
        return (
            main_img.safe_translation_getter("alt_text", any_language=True)
            or ""
        )
