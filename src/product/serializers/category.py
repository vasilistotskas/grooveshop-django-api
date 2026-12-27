from drf_spectacular.helpers import lazy_serializer
from drf_spectacular.utils import extend_schema_field
from parler_rest.serializers import TranslatableModelSerializer
from rest_framework import serializers

from core.api.schema import generate_schema_multi_lang
from core.utils.serializers import TranslatedFieldExtended
from product.models.category import ProductCategory
from videos.serializers import EmbeddedVideosMixin


@extend_schema_field(generate_schema_multi_lang(ProductCategory))
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    pass


class ProductCategorySerializer(
    EmbeddedVideosMixin,
    TranslatableModelSerializer,
    serializers.ModelSerializer[ProductCategory],
):
    translations = TranslatedFieldsFieldExtend(shared_model=ProductCategory)
    # The storefront's category rail (Product/Categories/Slider.vue)
    # renders ``item.mainImagePath``, but no category serializer exposed
    # it — so every tile fell through to ImgWithFallback's placeholder,
    # however many ProductCategoryImage rows the merchant had uploaded.
    # Empty string when the category has no MAIN image, matching the
    # model property.
    main_image_path = serializers.CharField(read_only=True)
    # The MAIN image's alt text in the request language; empty when the
    # category has no main image or the merchant wrote none.
    main_image_alt = serializers.CharField(read_only=True)
    # Active products in the category and all its descendants, annotated
    # by ``for_list()`` (no query per row).
    recursive_product_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = ProductCategory
        fields = (
            "id",
            "translations",
            "embedded_videos",
            "slug",
            "active",
            "parent",
            "level",
            "tree_id",
            "main_image_path",
            "main_image_alt",
            "recursive_product_count",
            "created_at",
            "updated_at",
            "uuid",
        )
        read_only_fields = (
            "id",
            "level",
            "tree_id",
            "main_image_path",
            "main_image_alt",
            "recursive_product_count",
            "created_at",
            "updated_at",
            "uuid",
        )


class ProductCategoryDetailSerializer(ProductCategorySerializer):
    children = serializers.SerializerMethodField()

    @extend_schema_field(
        lazy_serializer(
            "product.serializers.category.ProductCategorySerializer"
        )(many=True)
    )
    def get_children(self, obj: ProductCategory):
        """The category's children a caller may see.

        Through the same ``visible_to`` gate as the endpoints
        themselves: ``obj.get_children()`` returned every child, so the
        storefront drew a pill for an inactive subcategory under its
        parent's title, linking to a page that 404s (the demo store's
        ``demo-chargers-cables``, on staging and production).
        """
        request = self.context.get("request")
        children = (
            ProductCategory.objects.for_list()
            .filter(parent=obj)
            .visible_to(getattr(request, "user", None))
            .order_by("sort_order", "pk")
        )
        return ProductCategorySerializer(
            children, many=True, context=self.context
        ).data

    class Meta(ProductCategorySerializer.Meta):
        fields = (
            *ProductCategorySerializer.Meta.fields,
            "children",
        )


class ProductCategoryWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[ProductCategory]
):
    translations = TranslatedFieldsFieldExtend(shared_model=ProductCategory)

    class Meta:
        model = ProductCategory
        fields = (
            "translations",
            "slug",
            "active",
            "parent",
        )
        read_only_fields = ()

    def validate_parent(self, value: ProductCategory) -> ProductCategory:
        if value and self.instance:
            if value == self.instance:
                raise serializers.ValidationError(
                    "Category cannot be its own parent.",
                    code="category_own_parent",
                )
            if value in self.instance.get_descendants():
                raise serializers.ValidationError(
                    "Category cannot have a descendant as parent.",
                    code="category_descendant_parent",
                )
        return value

    def validate_slug(self, value: str) -> str:
        if not value:
            raise serializers.ValidationError(
                "Slug is required.", code="slug_required"
            )

        queryset = ProductCategory.objects.filter(slug=value)
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError(
                "A category with this slug already exists.", code="slug_taken"
            )

        return value
