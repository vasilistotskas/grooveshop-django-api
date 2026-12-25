from django import forms
from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from core.filters.camel_case_filters import CamelCaseTimeStampFilterSet
from core.filters.core import (
    MetaDataFilterMixin,
    UUIDFilterMixin,
)
from product.attribute_selection import AttributeSelection
from product.models.brand import Brand
from product.models.category import ProductCategory
from product.models.product import Product
from tag.models.tag import Tag
from tag.models.tagged_item import TaggedItem


class IntegerInFilter(filters.BaseInFilter, filters.Filter):
    """Comma-separated whole numbers; anything else is a 400."""

    field_class = forms.IntegerField


class ProductFilter(
    UUIDFilterMixin,
    MetaDataFilterMixin,
    CamelCaseTimeStampFilterSet,
):
    id = filters.NumberFilter(field_name="id")
    id__in = IntegerInFilter(
        field_name="id",
        help_text=_("Filter by multiple product IDs (comma-separated)"),
    )
    sku = filters.CharFilter(field_name="sku", lookup_expr="icontains")
    active = filters.BooleanFilter(field_name="active")

    min_price = filters.NumberFilter(
        field_name="price",
        lookup_expr="gte",
        help_text="Minimum price",
    )
    max_price = filters.NumberFilter(
        field_name="price",
        lookup_expr="lte",
        help_text="Maximum price",
    )
    min_effective_price = filters.NumberFilter(
        field_name="effective_price",
        lookup_expr="gte",
        help_text=(
            "Minimum price the customer pays now (VAT, markdown and "
            "unconditional automatic promotions included)"
        ),
    )
    max_effective_price = filters.NumberFilter(
        field_name="effective_price",
        lookup_expr="lte",
        help_text=(
            "Maximum price the customer pays now (VAT, markdown and "
            "unconditional automatic promotions included)"
        ),
    )
    min_stock = filters.NumberFilter(
        field_name="stock",
        lookup_expr="gte",
        help_text="Minimum stock quantity",
    )
    max_stock = filters.NumberFilter(
        field_name="stock",
        lookup_expr="lte",
        help_text="Maximum stock quantity",
    )
    in_stock = filters.BooleanFilter(
        method="filter_in_stock",
        help_text="Filter products that are in stock (stock > 0)",
    )

    min_discount_percent = filters.NumberFilter(
        field_name="discount_percent",
        lookup_expr="gte",
        help_text="Minimum discount percentage",
    )
    min_announced_discount_percent = filters.NumberFilter(
        method="filter_min_announced_discount_percent",
        help_text=(
            "Minimum announced discount percentage: only products with an "
            "Omnibus prior price, computed from it"
        ),
    )
    max_discount_percent = filters.NumberFilter(
        field_name="discount_percent",
        lookup_expr="lte",
        help_text="Maximum discount percentage",
    )
    min_discount = filters.NumberFilter(
        method="filter_min_discount",
        help_text="Minimum discount value amount",
    )
    max_discount = filters.NumberFilter(
        method="filter_max_discount",
        help_text="Maximum discount value amount",
    )
    on_offer = filters.BooleanFilter(
        method="filter_on_offer",
        help_text=(
            "Filter products on offer: carrying a markdown, or covered by a "
            "live automatic promotion on products or categories. Free "
            "shipping, or a promotion on the whole order, does not count"
        ),
    )
    has_discount = filters.BooleanFilter(
        method="filter_has_discount",
        help_text="Filter products that have a discount",
    )

    category = filters.CharFilter(
        field_name="category__id",
        method="filter_category",
        help_text="Filter by category ID (supports multiple IDs separated by underscore)",
    )
    category_id = filters.NumberFilter(
        field_name="category__id",
        help_text="Filter by exact category ID",
    )
    brand = filters.ModelMultipleChoiceFilter(
        field_name="brand",
        queryset=Brand.objects.none(),
        help_text=(
            "Filter by brand IDs: a product of any of them (repeat the "
            "parameter)"
        ),
    )
    tags = filters.ModelMultipleChoiceFilter(
        field_name="tags",
        queryset=Tag.objects.none(),
        method="filter_tags",
        help_text=(
            "Filter by active tag IDs: a product with any of them (repeat "
            "the parameter)"
        ),
    )

    min_view_count = filters.NumberFilter(
        field_name="view_count",
        lookup_expr="gte",
        help_text="Minimum view count",
    )
    max_view_count = filters.NumberFilter(
        field_name="view_count",
        lookup_expr="lte",
        help_text="Maximum view count",
    )

    min_review_average = filters.NumberFilter(
        method="filter_min_review_average",
        help_text="Minimum review average rating",
    )
    max_review_average = filters.NumberFilter(
        method="filter_max_review_average",
        help_text="Maximum review average rating",
    )

    min_likes = filters.NumberFilter(
        method="filter_min_likes",
        help_text="Minimum likes count",
    )
    max_likes = filters.NumberFilter(
        method="filter_max_likes",
        help_text="Maximum likes count",
    )

    min_weight = filters.NumberFilter(
        field_name="weight",
        lookup_expr="gte",
        help_text="Minimum weight",
    )
    max_weight = filters.NumberFilter(
        field_name="weight",
        lookup_expr="lte",
        help_text="Maximum weight",
    )

    attribute_value = filters.NumberFilter(
        field_name="product_attributes__attribute_value_id",
        help_text="Filter by attribute value ID",
    )
    attribute_value__in = IntegerInFilter(
        field_name="product_attributes__attribute_value_id",
        method="filter_attribute_value__in",
        help_text=(
            "Filter by multiple attribute value IDs (comma-separated). "
            "Values of the same attribute are alternatives (any of them); "
            "values of different attributes must all match."
        ),
    )
    attribute = filters.NumberFilter(
        field_name="product_attributes__attribute_value__attribute_id",
        help_text="Filter by attribute ID",
    )
    attribute__in = filters.BaseInFilter(
        field_name="product_attributes__attribute_value__attribute_id",
        help_text="Filter by multiple attribute IDs (comma-separated)",
    )

    class Meta:
        model = Product
        fields = {
            "id": ["exact"],
            "sku": ["exact", "icontains"],
            "active": ["exact"],
            "price": ["exact", "gte", "lte"],
            "stock": ["exact", "gte", "lte"],
            "discount_percent": ["exact", "gte", "lte"],
            "view_count": ["exact", "gte", "lte"],
            "weight": ["exact", "gte", "lte"],
            "category": ["exact"],
            "created_at": ["gte", "lte", "date"],
            "updated_at": ["gte", "lte", "date"],
            "deleted_at": ["gte", "lte", "date"],
            "is_deleted": ["exact"],
            "uuid": ["exact"],
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.filters["brand"].queryset = Brand.objects.all()
        # Active tags only, as on the blog: an inactive tag is hidden from
        # the storefront, so an id of one is the same 400 as an unknown id
        # rather than an oracle for "this tag exists but is hidden".
        self.filters["tags"].queryset = Tag.objects.filter(active=True)

    def filter_tags(self, queryset, name, value):
        """Products carrying any of the tags (one subquery, no join: a
        product with two matching tags is still one row)."""
        tag_ids = [tag.pk for tag in value]
        if not tag_ids:
            return queryset
        tagged = TaggedItem.objects.filter(
            content_type=ContentType.objects.get_for_model(Product),
            tag_id__in=tag_ids,
        ).values("object_id")
        return queryset.filter(id__in=tagged)

    def filter_attribute_value__in(self, queryset, name, value):
        """Alternatives within one attribute, every attribute narrowing."""
        return AttributeSelection.from_value_ids(value).filter_products(
            queryset
        )

    def filter_category(self, queryset, name, value):
        """Filter by category including descendant categories."""
        category_ids = [cid.strip() for cid in value.split("_") if cid.strip()]
        if not category_ids:
            return queryset

        categories = ProductCategory.objects.filter(id__in=category_ids)
        if not categories.exists():
            return queryset.none()

        all_ids = ProductCategory.objects.get_queryset_descendants(
            categories, include_self=True
        ).values_list("id", flat=True)
        return queryset.filter(category__id__in=all_ids)

    def filter_in_stock(self, queryset, name, value):
        """Filter products that are in stock"""
        if value:
            return queryset.filter(stock__gt=0)
        return queryset.filter(stock=0)

    def filter_on_offer(self, queryset, name, value):
        """Filter products by whether they carry an ``offer_kind``"""
        return queryset.with_offer_kind().filter(
            offer_kind_annotation__isnull=not value
        )

    def filter_has_discount(self, queryset, name, value):
        """Filter products that have a discount"""
        if value:
            return queryset.filter(discount_percent__gt=0)
        return queryset.filter(discount_percent=0)

    def filter_min_announced_discount_percent(self, queryset, name, value):
        """Filter products announcing a reduction of at least ``value`` %"""
        if value is not None:
            return queryset.with_announced_discount_percent().filter(
                announced_discount_percent__gte=value
            )
        return queryset

    def filter_min_discount(self, queryset, name, value):
        """Filter products with minimum discount value"""
        if value is not None:
            return queryset.with_discount_value_annotation().filter(
                discount_value_annotation__gte=value
            )
        return queryset

    def filter_max_discount(self, queryset, name, value):
        """Filter products with maximum discount value"""
        if value is not None:
            return queryset.with_discount_value_annotation().filter(
                discount_value_annotation__lte=value
            )
        return queryset

    def filter_min_review_average(self, queryset, name, value):
        """Filter products with minimum review average"""
        if value is not None:
            return queryset.with_review_average().filter(
                review_average__gte=value
            )
        return queryset

    def filter_max_review_average(self, queryset, name, value):
        """Filter products with maximum review average"""
        if value is not None:
            return queryset.with_review_average().filter(
                review_average__lte=value
            )
        return queryset

    def filter_min_likes(self, queryset, name, value):
        """Filter products with minimum likes count"""
        if value is not None:
            return queryset.with_likes_count().filter(likes_count__gte=value)
        return queryset

    def filter_max_likes(self, queryset, name, value):
        """Filter products with maximum likes count"""
        if value is not None:
            return queryset.with_likes_count().filter(likes_count__lte=value)
        return queryset
