from __future__ import annotations

from django.contrib.postgres.indexes import BTreeIndex
from django.db import models, transaction
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django_stubs_ext.db.models import TypedModelMeta
from parler.models import TranslatableModel, TranslatedFields

from core.fields.image import ImageAndSvgField, ImageSizeModelMixin
from core.fields.url import WebURLField
from core.models import SortableModel, TimeStampMixinModel, UUIDModel
from core.utils.files import UniqueUploadTo
from core.utils.image_paths import image_to_media_path
from product.managers.image import ProductImageManager

#: The formats a product image may be (contract names).
PRODUCT_IMAGE_FORMATS = ("jpeg", "png", "webp", "avif", "svg")


class ProductImage(
    ImageSizeModelMixin,
    TranslatableModel,
    TimeStampMixinModel,
    SortableModel,
    UUIDModel,
):
    ordering_scope = ("product",)

    id = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(
        "product.Product",
        related_name="images",
        on_delete=models.CASCADE,
        verbose_name=_("Product"),
    )
    image = ImageAndSvgField(
        _("Image"),
        upload_to=UniqueUploadTo("uploads/products"),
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
    is_main = models.BooleanField(_("Is Main"), default=False)
    # Where a catalogue import fetched the file from, and the digest of
    # the bytes kept, so a second import skips an image it already has.
    source_url = WebURLField(
        _("Source URL"), max_length=2048, blank=True, default="", db_default=""
    )
    source_sha256 = models.CharField(
        _("Source SHA-256"),
        max_length=64,
        blank=True,
        default="",
        db_default="",
    )
    translations = TranslatedFields(
        alt_text=models.CharField(
            _("Alt Text"),
            max_length=255,
            blank=True,
            null=True,
            help_text=_(
                "Describes the photo for screen readers and search engines."
            ),
        ),
    )

    objects: ProductImageManager = ProductImageManager()
    alt_text: str | None

    class Meta(TypedModelMeta):
        verbose_name = _("Product Image")
        verbose_name_plural = _("Product Images")
        ordering = ["sort_order"]
        indexes = [
            *TimeStampMixinModel.Meta.indexes,
            *SortableModel.Meta.indexes,
            BTreeIndex(
                fields=["product", "is_main"],
                name="prod_img_product_is_main_ix",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["product"],
                condition=models.Q(is_main=True),
                name="unique_main_product_image",
            ),
        ]

    def __str__(self):
        product_name = self.product.safe_translation_getter(
            "name", any_language=True
        )
        if self.is_main:
            return gettext("%(product)s image (main)") % {
                "product": product_name
            }
        return gettext("%(product)s image (secondary)") % {
            "product": product_name
        }

    def _forget_another_source(self) -> None:
        """A file that someone put in the place of the fetched one is not from
        its address, which an import takes ``source_url`` for."""
        if self.pk is None or not (self.source_url or self.source_sha256):
            return
        stored = (
            ProductImage.objects.filter(
                pk=self.pk,
                source_url=self.source_url,
                source_sha256=self.source_sha256,
            )
            .values_list("image", flat=True)
            .first()
        )
        if stored is not None and stored != self.image.name:
            self.source_url = self.source_sha256 = ""

    def save(self, *args, **kwargs):
        self._forget_another_source()
        with transaction.atomic():
            if self.is_main and self.product_id:
                # Before the first of the others is written.
                self.hold_ordering()
                ProductImage.objects.filter(
                    product_id=self.product_id, is_main=True
                ).exclude(pk=self.pk).update(is_main=False)

            super().save(*args, **kwargs)

    @property
    def main_image_path(self) -> str:
        # Returns ``media/{schema}/uploads/products/{filename}`` under
        # TenantFileSystemStorage so media-stream + Nuxt can resolve
        # the file on any tenant. See core.utils.image_paths.
        return image_to_media_path(self.image)
