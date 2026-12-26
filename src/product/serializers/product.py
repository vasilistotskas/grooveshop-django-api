from functools import cached_property
from typing import Any

from django.db import connection
from django.db.models import Count
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from djmoney.money import Money
from drf_spectacular.utils import (
    extend_schema_field,
)
from measurement.measures import Weight
from parler_rest.serializers import TranslatableModelSerializer
from parler_rest.utils import create_translated_fields_serializer
from rest_framework import serializers
from rest_framework.fields import get_attribute
from rest_framework.relations import PrimaryKeyRelatedField

from core.api.image_field import MainImageSizeMixin
from core.api.schema import generate_schema_multi_lang
from core.api.serializers import MeasurementSerializerField
from core.api.url_field import WebURLField
from core.utils.sanitize import has_visible_content
from core.utils.serializers import TranslatedFieldExtended
from core.utils.translations import parler_options
from loyalty.services import LoyaltyService, PointsRates
from product import safety
from product.enum.review import RateEnum
from product.models.brand import Brand
from product.models.category import ProductCategory
from product.models.product import Product, net_quantity_problem
from product.serializers.per_unit import PricePerUnitSerializer
from product.serializers.product_attribute import ProductAttributeSerializer
from promotion.enum import OfferKind
from tenant.features import feature_on
from vat.models import Vat
from videos.serializers import EmbeddedVideosMixin

#: The warnings a product page shows, per language: only its own payload
#: carries them (``ProductSafetySerializer``).
SAFETY_TRANSLATED_FIELDS = ("safety_information",)
PRODUCT_TRANSLATED_FIELDS = tuple(
    name
    for name in parler_options(Product).get_all_fields()
    if name not in SAFETY_TRANSLATED_FIELDS
)


@extend_schema_field(
    generate_schema_multi_lang(Product, fields=PRODUCT_TRANSLATED_FIELDS)
)
class TranslatedFieldsFieldExtend(TranslatedFieldExtended):
    """A product's translated texts, without its safety information, which
    would otherwise be in every row that nests a product."""

    def __init__(self, **kwargs):
        super().__init__(
            shared_model=Product,
            serializer_class=create_translated_fields_serializer(
                Product,
                related_name="translations",
                meta={"fields": list(PRODUCT_TRANSLATED_FIELDS)},
            ),
            **kwargs,
        )


# What a product card, the sitemap and the RSS feed read of a
# translation; the SEO copy belongs to the product page.
LIST_TRANSLATED_FIELDS = ("name", "description")


@extend_schema_field(
    generate_schema_multi_lang(Product, fields=LIST_TRANSLATED_FIELDS)
)
class ListTranslatedFieldsField(TranslatedFieldExtended):
    pass


class AnnouncedReductionStartField(serializers.DateTimeField):
    """When the reduction in force began, only while one may be announced.

    ``Product.reduction_started_at`` is also set while a reduction
    exists but announces nothing (no 30-day reference), so it is read
    together with ``prior_price``: the date is shown exactly when the
    prior price is, and ``null`` otherwise. Reading both attributes by
    name lets a model instance and an agent row dict share it.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("read_only", True)
        kwargs.setdefault("allow_null", True)
        kwargs["source"] = "*"
        super().__init__(**kwargs)

    def get_attribute(self, instance):
        if get_attribute(instance, ["prior_price"]) is None:
            return None
        return get_attribute(instance, ["reduction_started_at"])


class EffectivePriceFieldsSerializer(serializers.Serializer):
    """What a shopper pays and the Omnibus-lawful announcement of it.

    One definition for every serializer that shows a product's price, so
    the shapes cannot drift between the catalogue and the agent surface.
    """

    # What a consumer pays now, promotions that need nothing from the
    # basket included; ``final_price`` stops at VAT and the markdown.
    effective_price = MoneyField(
        max_digits=11, decimal_places=2, read_only=True, allow_null=True
    )
    # The EU Omnibus reference: the lowest price of the 30 days before the
    # current reduction began. ``null`` means nothing may be announced.
    prior_price = MoneyField(
        max_digits=11, decimal_places=2, read_only=True, allow_null=True
    )
    announced_discount_percent = serializers.IntegerField(
        read_only=True, allow_null=True
    )
    # When that reduction began: the start of the period ``prior_price``
    # is the reference for. ``null`` whenever ``prior_price`` is.
    reduction_started_at = AnnouncedReductionStartField()
    # ``null`` for a product without a net quantity. ``required=False``, like
    # ``offer_kind``: a storefront generated from this schema can be live
    # before the release that sends it.
    price_per_unit = PricePerUnitSerializer(required=False, allow_null=True)


#: The database range of ``Product.stock``, the bounds its column enforces.
_STOCK_FIELD = Product.stock.field
_STOCK_RANGE = connection.ops.integer_field_range(
    _STOCK_FIELD.get_internal_type()
)


# Zeroes the star average and review count of a store whose reviews are
# hidden: zero is what a product with no reviews serves, so the fields
# keep their shape. A comment, not a docstring: drf-spectacular would
# publish a docstring as the description of every serializer below it.
class HiddenReviewsMixin(serializers.Serializer):
    @cached_property
    def reviews_visible(self) -> bool:
        # One read per response: a list renders every row through the
        # same child serializer.
        return feature_on("product_reviews")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self.reviews_visible:
            data["review_average"] = 0.0
            data["review_count"] = 0
        return data


# The loyalty points one unit of a product earns at the store's base rate:
# no tier multiplier, which depends on who is signed in. Public and the same
# for every visitor, so it is safe in a cached response; a signed-in
# shopper's tier-adjusted number is the loyalty endpoint's. A comment, not a
# docstring: drf-spectacular would publish a docstring as the description of
# every serializer below it.
class PotentialPointsMixin(serializers.Serializer):
    potential_points = serializers.SerializerMethodField()

    @cached_property
    def points_rates(self) -> PointsRates | None:
        # One read per response, like ``reviews_visible``: a list prices
        # every card with the same rates. None while loyalty is off.
        return LoyaltyService.active_points_rates()

    @extend_schema_field(serializers.IntegerField(min_value=0))
    def get_potential_points(self, obj: Product) -> int:
        rates = self.points_rates
        if rates is None:
            return 0
        return LoyaltyService.calculate_item_points(obj, 1, rates)


# The size of the product's main image, a ``ProductImage`` row
# (``Product.main_image``, prefetched by the queryset optimizers).
class ProductMainImageSizeMixin(MainImageSizeMixin):
    main_image_width = serializers.IntegerField(read_only=True, allow_null=True)
    main_image_height = serializers.IntegerField(
        read_only=True, allow_null=True
    )

    def to_representation(self, instance: Product) -> dict[str, Any]:
        # ``main_image_path`` and the two sizes each read
        # ``Product.main_image``: without the optimizers' prefetch that is
        # one query each. Resolve it once, the way the prefetch would.
        if (
            getattr(instance, "_prefetched_main_images", None) is None
            and getattr(instance, "_prefetched_images", None) is None
        ):
            main = instance.main_image
            instance._prefetched_main_images = [main] if main else []
        return super().to_representation(instance)


class ProductCardSerializer(
    EmbeddedVideosMixin,
    ProductMainImageSizeMixin,
    HiddenReviewsMixin,
    PotentialPointsMixin,
    TranslatableModelSerializer,
    serializers.ModelSerializer[Product],
    EffectivePriceFieldsSerializer,
):
    """The product list's row: what a product card, the sitemap and the
    RSS feed read.

    A product's attributes, gallery and variant group are the product
    page's (``ProductRetrieveSerializer``) and the catalogue feed's
    (``/product/feed``, ``ProductSerializer``). Built from
    ``Product.objects.for_list()``.
    """

    translations = ListTranslatedFieldsField(
        shared_model=Product,
        serializer_class=create_translated_fields_serializer(
            Product,
            related_name="translations",
            meta={"fields": list(LIST_TRANSLATED_FIELDS)},
        ),
    )
    brand_name = serializers.CharField(
        source="brand.name", read_only=True, allow_null=True
    )
    final_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    # The card announces a reduction by its prior price and percentage;
    # when it began is the product page's to say.
    reduction_started_at = None

    class Meta:
        model = Product
        fields = (
            "id",
            "translations",
            "embedded_videos",
            "slug",
            "category",
            "brand_name",
            "stock",
            "low_stock_threshold",
            "active",
            "final_price",
            "effective_price",
            "prior_price",
            "announced_discount_percent",
            "price_per_unit",
            "potential_points",
            "main_image_path",
            "main_image_width",
            "main_image_height",
            "review_average",
            "review_count",
            "created_at",
            "updated_at",
            "uuid",
        )
        read_only_fields = fields


# The merchant's markdown (``Product.discount_percent``) is an input, not an
# announcement: a "was" price struck through and a "-N%" badge built from it
# carry no prior price, which the EU Omnibus rule requires. The read payload
# shows ``prior_price`` and ``announced_discount_percent``; the markdown is
# written through ``ProductWriteSerializer``.
class ProductSerializer(
    EmbeddedVideosMixin,
    ProductMainImageSizeMixin,
    HiddenReviewsMixin,
    PotentialPointsMixin,
    TranslatableModelSerializer,
    serializers.ModelSerializer[Product],
    EffectivePriceFieldsSerializer,
):
    translations = TranslatedFieldsFieldExtend()
    # Read-only (every row carries it), declared with the column's own
    # range: a read-only ModelSerializer field drops its validators, and
    # with them the schema's minimum and maximum.
    stock = serializers.IntegerField(
        read_only=True,
        label=_STOCK_FIELD.verbose_name,
        min_value=_STOCK_RANGE[0],
        max_value=_STOCK_RANGE[1],
    )
    # Required: a product without a rate is priced and invoiced at 0%.
    vat = PrimaryKeyRelatedField(queryset=Vat.objects.all())
    brand_name = serializers.CharField(
        source="brand.name", read_only=True, allow_null=True
    )
    price = MoneyField(max_digits=11, decimal_places=2)
    final_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    vat_value = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    weight = MeasurementSerializerField(
        measurement=Weight, required=False, allow_null=True
    )
    attributes = ProductAttributeSerializer(
        source="product_attributes", many=True, read_only=True
    )
    # The group's translated name, in the request language. ``null``
    # without a group or without a name.
    variant_group_title = serializers.SerializerMethodField()
    image_paths = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    # Reads the ``with_offer_kind()`` annotation and nothing else: a
    # product nested in a cart, order or favourite line comes from a
    # queryset without it, and resolving it per row would add a query to
    # every line of surfaces that show no offer badge. Those payloads
    # carry ``null``; the catalogue feed and detail annotate.
    # ``required=False``, NOT ``read_only=True``: drf-spectacular marks
    # every read-only field as always present, and a storefront that
    # deploys before the API would then reject the old payload.
    offer_kind = serializers.ChoiceField(
        source="offer_kind_annotation",
        choices=OfferKind.choices,
        allow_null=True,
        required=False,
    )

    class Meta:
        model = Product
        fields = (
            "id",
            "translations",
            "embedded_videos",
            "slug",
            "gtin",
            "mpn",
            "category",
            "variant_group",
            "brand",
            "brand_name",
            "price",
            "vat",
            "view_count",
            "stock",
            "low_stock_threshold",
            "active",
            "weight",
            "vat_percent",
            "vat_value",
            "final_price",
            "effective_price",
            "prior_price",
            "announced_discount_percent",
            "reduction_started_at",
            "price_per_unit",
            "potential_points",
            "main_image_path",
            "main_image_width",
            "main_image_height",
            "image_paths",
            "review_average",
            "review_count",
            "likes_count",
            "created_at",
            "updated_at",
            "uuid",
            "attributes",
            "offer_kind",
            "variant_group_title",
        )

        read_only_fields = (
            "id",
            "gtin",
            "mpn",
            # Product.category is SET_NULL and optional in the admin, so a
            # product can have none: read-only, the model field makes it
            # nullable in the schema.
            "category",
            "variant_group",
            "brand",
            "brand_name",
            "vat_percent",
            "vat_value",
            "final_price",
            "effective_price",
            "prior_price",
            "announced_discount_percent",
            "reduction_started_at",
            "main_image_path",
            "main_image_width",
            "main_image_height",
            "image_paths",
            "review_average",
            "review_count",
            "likes_count",
            "view_count",
            # Responses only (writes go through ProductWriteSerializer), so
            # the schema states what every row carries: a non-null model
            # field. ``stock`` is declared above to keep its range.
            "active",
            "low_stock_threshold",
            "created_at",
            "updated_at",
            "uuid",
            "attributes",
        )

    def get_variant_group_title(self, obj: Product) -> str | None:
        group = obj.variant_group
        if group is None:
            return None
        return group.safe_translation_getter("name") or None


class ProductFeedSerializer(ProductSerializer):
    """A product as the catalogue feed (``/product/feed``) publishes it:
    ``ProductSerializer`` plus the identifier declaration and
    Google Merchant ``product_highlight``
    list. Only the feed prefetches the highlights
    (``ProductQuerySet.for_feed``), so only the feed renders them."""

    has_no_identifiers = serializers.BooleanField(read_only=True)
    highlights = serializers.SerializerMethodField()

    class Meta(ProductSerializer.Meta):
        fields = (
            *ProductSerializer.Meta.fields,
            "highlights",
            "has_no_identifiers",
        )

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_highlights(self, obj: Product) -> list[str]:
        """The highlights written in the request language, in the
        merchant's order. A highlight with no text in that language is
        left out, never replaced by another language's: Google requires
        the feed's language to match its text.

        Reads the prefetched translations and nothing else
        (``translations.all()``), so a missing language costs no query.
        """
        language = get_language()
        return [
            translation.text
            for highlight in obj.highlights.all()
            for translation in highlight.translations.all()
            if translation.language_code == language
        ]


class RatingDistributionSerializer(serializers.Serializer):
    rate = serializers.IntegerField()
    count = serializers.IntegerField()


class ProductDetailSerializer(ProductSerializer):
    class Meta(ProductSerializer.Meta):
        fields = (*ProductSerializer.Meta.fields, "price_drop_alerts_enabled")
        read_only_fields = (
            *ProductSerializer.Meta.read_only_fields,
            "price_drop_alerts_enabled",
        )


@extend_schema_field(
    generate_schema_multi_lang(Product, fields=SAFETY_TRANSLATED_FIELDS)
)
class SafetyTranslationsField(TranslatedFieldExtended):
    """Only the languages whose text shows something: an emptied editor
    field stores ``<p></p>``."""

    def to_representation(self, value):
        return {
            language: fields
            for language, fields in super().to_representation(value).items()
            if has_visible_content(fields["safety_information"])
        }


class SafetyContactSerializer(serializers.Serializer):
    """Who makes the product or answers for it in the European Union.

    A member is null when it is not known. Lines of the postal address are
    separated by a line break.
    """

    name = serializers.CharField(read_only=True, allow_null=True)
    postal_address = serializers.CharField(read_only=True, allow_null=True)
    # Not an ``EmailField``: a store that is the manufacturer shows its
    # ``INVOICE_SELLER_EMAIL``, which is saved unchecked, and a consumer
    # that validates the format would refuse the whole product.
    email = serializers.CharField(read_only=True, allow_null=True)
    website = WebURLField(read_only=True, allow_null=True)


class ProductSafetySerializer(serializers.Serializer):
    """What Regulation (EU) 2023/988 art. 19 asks an offer to show.

    The product's manufacturer (its own, else its brand's), the responsible
    person when the manufacturer is outside the European Union, and the
    warnings and safety information in each language they are written in.
    """

    manufacturer = SafetyContactSerializer(read_only=True, allow_null=True)
    responsible_person = SafetyContactSerializer(
        read_only=True, allow_null=True
    )
    translations = SafetyTranslationsField(
        read_only=True,
        shared_model=Product,
        serializer_class=create_translated_fields_serializer(
            Product,
            related_name="translations",
            meta={"fields": list(SAFETY_TRANSLATED_FIELDS)},
        ),
    )


class ProductRetrieveSerializer(ProductDetailSerializer):
    """The product page's own payload.

    ``ProductDetailSerializer`` is also nested in list payloads
    (favourites), where the distribution query would run once per row,
    so the extra fields live on this single-object subclass.
    """

    rating_distribution = serializers.SerializerMethodField()
    product_safety = serializers.SerializerMethodField()

    class Meta(ProductDetailSerializer.Meta):
        fields = (
            *ProductDetailSerializer.Meta.fields,
            "rating_distribution",
            "product_safety",
        )
        read_only_fields = (
            *ProductDetailSerializer.Meta.read_only_fields,
            "rating_distribution",
            "product_safety",
        )

    @extend_schema_field(ProductSafetySerializer(allow_null=True))
    def get_product_safety(self, obj: Product) -> dict[str, Any] | None:
        """``null`` when there is nothing at all to show."""
        manufacturer = obj.effective_manufacturer
        data = ProductSafetySerializer(
            {
                "manufacturer": safety.manufacturer_contact(manufacturer),
                "responsible_person": safety.responsible_contact(manufacturer),
                "translations": obj.translations,
            },
            context=self.context,
        ).data
        return data if any(data.values()) else None

    @extend_schema_field(RatingDistributionSerializer(many=True))
    def get_rating_distribution(self, obj: Product) -> list[dict[str, int]]:
        """Approved reviews per rate, one row for every ``RateEnum`` value.

        The scale is ``RateEnum`` (1-10), not five stars; rates nobody
        used come back as ``count: 0`` so the client never has to fill
        gaps. Approved only, like the public review list: a pending or
        rejected review must not move the bars.
        """
        # Hidden reviews hide the bars too: all zeros, without the query.
        counts = (
            dict(
                obj.reviews.get_queryset()
                .approved()
                .order_by()
                .values_list("rate")
                .annotate(count=Count("pk"))
            )
            if self.reviews_visible
            else {}
        )
        return [
            {"rate": rate, "count": counts.get(rate, 0)}
            for rate in RateEnum.values
        ]


class ProductWriteSerializer(
    TranslatableModelSerializer, serializers.ModelSerializer[Product]
):
    # Matches the model's nullability, like ``vat``: a product the admin
    # saved without a category, or whose category was deleted, must
    # round-trip through a PUT of its own payload.
    category = PrimaryKeyRelatedField(
        queryset=ProductCategory.objects.all(), required=False, allow_null=True
    )
    # See ProductSerializer.vat.
    vat = PrimaryKeyRelatedField(queryset=Vat.objects.all())
    brand = PrimaryKeyRelatedField(
        queryset=Brand.objects.all(), required=False, allow_null=True
    )
    price = MoneyField(max_digits=11, decimal_places=2)
    weight = MeasurementSerializerField(
        measurement=Weight, required=False, allow_null=True
    )
    translations = TranslatedFieldsFieldExtend()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if (
            self.instance is not None
            and self.instance.has_no_identifiers
            and (attrs.get("gtin") or attrs.get("mpn"))
        ):
            raise serializers.ValidationError(
                _(
                    "Clear the declaration in the product admin before "
                    "adding a GTIN or MPN."
                ),
                code="product_has_no_identifiers",
            )
        if problem := net_quantity_problem(
            *(
                attrs.get(name, getattr(self.instance, name, empty))
                for name, empty in (
                    ("net_quantity", None),
                    ("net_quantity_unit", ""),
                )
            )
        ):
            field, message = problem
            raise serializers.ValidationError(
                {field: message}, code="net_quantity_incomplete"
            )
        return attrs

    def validate_price(self, value: Money) -> Money:
        if value.amount <= 0:
            raise serializers.ValidationError(
                _("Price must be greater than zero."), code="price_not_positive"
            )
        if value.amount > 99999:
            raise serializers.ValidationError(
                _("Price cannot exceed 99,999."), code="price_too_large"
            )
        return value

    def validate_stock(self, value: int) -> int:
        if value < 0:
            raise serializers.ValidationError(
                _("Stock cannot be negative."), code="stock_negative"
            )
        return value

    def validate_discount_percent(self, value: int) -> int:
        if value < 0 or value > 100:
            raise serializers.ValidationError(
                _("Discount percent must be between 0 and 100."),
                code="discount_out_of_range",
            )
        return value

    def validate_slug(self, value: str) -> str:
        if not value:
            raise serializers.ValidationError(
                _("Slug is required."), code="slug_required"
            )

        queryset = Product.objects.filter(slug=value)
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.pk)

        if queryset.exists():
            raise serializers.ValidationError(
                _("A post with this slug already exists."), code="slug_taken"
            )

        return value

    class Meta:
        model = Product
        fields = (
            "translations",
            "slug",
            "gtin",
            "mpn",
            "category",
            "brand",
            "price",
            "vat",
            "stock",
            "weight",
            "net_quantity",
            "net_quantity_unit",
            "discount_percent",
            "active",
        )
