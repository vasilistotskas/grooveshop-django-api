"""The catalogue reads a product or category write needs: the ids it
takes (categories, tags, brands, VAT rates) and one product in full.

A product's cost price is never read: only the store's owner may see it
(``product.manage_cost_price``).
"""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.names import translated
from agent.actions.paging import PageInputSerializer, page, paged
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_CATALOG_READ
from product.models.brand import Brand
from product.models.category import ProductCategory
from product.models.product import Product
from tag.models.tag import Tag
from vat.models import Vat
from videos.serializers import EmbeddedVideosMixin

#: Every catalogue read's permission: the registry admits a read's
#: permission only from the scope's own app, so tags and VAT rates are read
#: under it too.
VIEW_PERMISSION = "product.view_product"


class CategoryRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    parent_id = serializers.IntegerField(allow_null=True)
    active = serializers.BooleanField(
        help_text="Its own switch: a category under a hidden one is hidden."
    )
    translations = translated(ProductCategory, ("name",))


class TagRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    active = serializers.BooleanField()
    translations = translated(Tag, ("label",))


class BrandRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class VatRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    value = serializers.DecimalField(
        max_digits=11, decimal_places=1, help_text="The rate, in percent."
    )


class GetProductInputSerializer(serializers.Serializer):
    product = PrimaryKeyRelatedField(
        queryset=Product.objects.exclude_deleted(),
        help_text=_("The id of the product to read, as list_products gives."),
    )


class ProductDetailSerializer(EmbeddedVideosMixin, serializers.Serializer):
    id = serializers.IntegerField()
    sku = serializers.CharField()
    slug = serializers.CharField()
    gtin = serializers.CharField()
    mpn = serializers.CharField()
    translations = translated(
        Product,
        (
            "name",
            "description",
            "seo_title",
            "seo_description",
            "seo_keywords",
        ),
    )
    category = serializers.IntegerField(source="category_id", allow_null=True)
    brand = serializers.IntegerField(source="brand_id", allow_null=True)
    tags = serializers.SerializerMethodField()
    vat = serializers.IntegerField(source="vat_id")
    vat_percent = serializers.DecimalField(max_digits=11, decimal_places=1)
    price = serializers.DecimalField(
        source="price.amount",
        max_digits=11,
        decimal_places=2,
        help_text="The price before VAT.",
    )
    discount_percent = serializers.DecimalField(max_digits=11, decimal_places=2)
    final_price = serializers.DecimalField(
        source="final_price.amount",
        max_digits=11,
        decimal_places=2,
        help_text="With VAT and the product's own discount.",
    )
    effective_price = serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        allow_null=True,
        help_text="What a shopper pays now, an automatic promotion "
        "included; null until it is computed.",
    )
    currency = serializers.CharField(source="price.currency")
    stock = serializers.IntegerField()
    active = serializers.BooleanField()
    image_paths = serializers.ListField(
        child=serializers.CharField(), help_text="The main photo first."
    )

    def get_tags(self, product: Product) -> list[int]:
        return sorted(product.tag_ids)


def list_product_categories(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    rows = ProductCategory.objects.prefetch_related("translations").order_by(
        "tree_id", "lft"
    )
    return page(rows, data)


def list_product_tags(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    rows = Tag.objects.prefetch_related("translations").order_by(
        "sort_order", "id"
    )
    return page(rows, data)


def list_brands(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    return page(Brand.objects.order_by("name", "id"), data)


def list_vat_rates(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    return page(Vat.objects.order_by("-value", "id"), data)


def get_product(user: Any, data: dict[str, Any]) -> Product:
    return data["product"]


def _list_action(
    name: str, title: Any, description: Any, row: Any, run: Any
) -> Action:
    return Action(
        name=name,
        title=title,
        description=description,
        scope=SCOPE_STAFF_CATALOG_READ,
        permission=VIEW_PERMISSION,
        tier=Tier.A,
        input_serializer=PageInputSerializer,
        output_serializer=paged(row),
        run=run,
        features=("catalogue",),
        read_only=True,
        destructive_hint=False,
        idempotent_hint=True,
    )


LIST_PRODUCT_CATEGORIES = _list_action(
    "list_product_categories",
    _("List product categories"),
    _(
        "Lists the product categories as a tree (each with its parent's id), "
        "hidden ones included, with their names per language. active is a "
        "category's own switch: one under a hidden category is hidden too. A "
        "product takes a category by its id."
    ),
    CategoryRowSerializer,
    list_product_categories,
)

LIST_PRODUCT_TAGS = _list_action(
    "list_product_tags",
    _("List product tags"),
    _(
        "Lists the product tags, switched off ones included, with their "
        "labels per language."
    ),
    TagRowSerializer,
    list_product_tags,
)

LIST_BRANDS = _list_action(
    "list_brands",
    _("List brands"),
    _("Lists the store's brands. A product takes a brand by its id."),
    BrandRowSerializer,
    list_brands,
)

LIST_VAT_RATES = _list_action(
    "list_vat_rates",
    _("List VAT rates"),
    _("Lists the store's VAT rates. A product needs one, taken by its id."),
    VatRowSerializer,
    list_vat_rates,
)

GET_PRODUCT = Action(
    name="get_product",
    title=_("Read a product"),
    description=_(
        "Reads one product: its texts in every language, category, brand, "
        "tags, VAT rate, stock, whether it is shown in the store (active) and "
        "its photos. It has three prices: price is before VAT; finalPrice "
        "adds VAT and takes off the product's own discount; effectivePrice is "
        "what a shopper pays now, automatic promotions included (empty until "
        "computed)."
    ),
    scope=SCOPE_STAFF_CATALOG_READ,
    permission=VIEW_PERMISSION,
    tier=Tier.A,
    input_serializer=GetProductInputSerializer,
    output_serializer=ProductDetailSerializer,
    run=get_product,
    features=("catalogue",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

ACTIONS: tuple[Action, ...] = (
    LIST_PRODUCT_CATEGORIES,
    LIST_PRODUCT_TAGS,
    LIST_BRANDS,
    LIST_VAT_RATES,
    GET_PRODUCT,
)
