"""What the product actions take.

``Product.price`` is before VAT and shoppers pay ``final_price``, so a price
is given as both and refused unless they match, by the product's own
arithmetic: the person approves the number shoppers will see.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.inputs import BoundedListField, missing_text, texts_input
from builder.models import MediaAsset
from product.models.brand import Brand
from product.models.category import ProductCategory
from product.models.product import Product
from product.validators import validate_gtin
from tag.models.tag import Tag
from vat.models import Vat

PRICE_MISMATCH = "price_mismatch"

#: The most tags and photos one call names.
MAX_PRODUCT_TAGS = 20
MAX_PRODUCT_PHOTOS = 10

#: The largest quantity the stock column holds.
MAX_STOCK = 2_147_483_647

PRODUCT_TEXTS = (
    "name",
    "description",
    "seo_title",
    "seo_description",
    "seo_keywords",
)
_ProductTexts = texts_input(Product, PRODUCT_TEXTS)

_NAME_REQUIRED = _("A name is required.")


def _price_field(label: Any, help_text: Any, **kwargs: Any) -> Any:
    return serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        min_value=0,
        label=label,
        help_text=help_text,
        **kwargs,
    )


def price_problem(
    price: Decimal, final_price: Decimal, vat: Vat, discount_percent: Decimal
) -> StrOrPromise | None:
    """Why *price* (before VAT) and *final_price* (what a shopper pays) do
    not name one price at *vat* and *discount_percent*, or ``None``."""
    if discount_percent > 0 >= price:
        return _("A discounted product needs a price above zero.")
    # The product's own arithmetic, so it cannot disagree with the shop.
    expected = Product(
        price=Money(price, settings.DEFAULT_CURRENCY),
        vat=vat,
        discount_percent=discount_percent,
    ).final_price.amount
    if expected == final_price:
        return None
    return _(
        "A price of %(price)s before VAT is %(expected)s to the shopper at "
        "%(vat)s%% VAT with the product's %(discount)s%% discount, not "
        "%(final)s."
    ) % {
        "price": price,
        "expected": expected,
        "vat": vat.value,
        "discount": discount_percent,
        "final": final_price,
    }


def _check_price(
    attrs: dict[str, Any], vat: Vat, discount_percent: Decimal
) -> None:
    """Both prices or neither, matching at *vat* and *discount_percent*,
    the ones the product will have."""
    if "price" not in attrs and "final_price" not in attrs:
        return
    if "price" not in attrs or "final_price" not in attrs:
        raise serializers.ValidationError(
            {
                "final_price": [
                    _(
                        "Give the price before VAT and the price a shopper "
                        "pays together."
                    )
                ]
            },
            code=PRICE_MISMATCH,
        )
    if problem := price_problem(
        attrs["price"], attrs["final_price"], vat, discount_percent
    ):
        raise serializers.ValidationError(
            {"final_price": [problem]}, code=PRICE_MISMATCH
        )


def _check_sku(attrs: dict[str, Any], product: Product | None) -> None:
    sku = attrs.get("sku")
    if not sku:
        return
    taken = Product.objects.filter(sku=sku)
    if product is not None:
        taken = taken.exclude(pk=product.pk)
    if taken.exists():
        raise serializers.ValidationError(
            {"sku": [_("Another product has this SKU.")]}, code="unique"
        )


class _ProductFieldsSerializer(serializers.Serializer):
    """The fields both the create and the inactive-product update take."""

    category = PrimaryKeyRelatedField(
        queryset=ProductCategory.objects.all(),
        required=False,
        label=_("Category"),
        help_text=_("The id of the product's category."),
    )
    brand = PrimaryKeyRelatedField(
        queryset=Brand.objects.all(),
        required=False,
        label=_("Brand"),
        help_text=_("The id of the product's brand."),
    )
    tags = BoundedListField(
        child=PrimaryKeyRelatedField(queryset=Tag.objects.all()),
        max_length=MAX_PRODUCT_TAGS,
        required=False,
        label=_("Tags"),
        help_text=_("The ids of the product's tags. Replaces the tags it has."),
    )
    sku = serializers.CharField(
        max_length=100,
        required=False,
        label=_("SKU"),
        help_text=_("The store's own product code. Left out, one is made."),
    )
    gtin = serializers.CharField(
        max_length=14,
        required=False,
        allow_blank=True,
        validators=[validate_gtin],
        label=_("GTIN"),
        help_text=_("The barcode number: 8, 12, 13 or 14 digits."),
    )
    mpn = serializers.CharField(
        max_length=70,
        required=False,
        allow_blank=True,
        label=_("MPN"),
        help_text=_("The manufacturer's part number."),
    )
    stock = serializers.IntegerField(
        min_value=0,
        max_value=MAX_STOCK,
        required=False,
        label=_("Stock"),
        help_text=_("Units in stock."),
    )
    photos = BoundedListField(
        child=PrimaryKeyRelatedField(queryset=MediaAsset.objects.all()),
        max_length=MAX_PRODUCT_PHOTOS,
        required=False,
        label=_("Photos"),
        help_text=_(
            "Ids of images in the store's media library (find_media), added "
            "to the product's photos; the first is the main one if it has "
            "none. An image cannot be added from a web link."
        ),
    )


class CreateProductInputSerializer(_ProductFieldsSerializer):
    translations = _ProductTexts(
        label=_("Texts"),
        help_text=_(
            "The product's texts by language code: name, description (HTML) "
            "and the SEO fields."
        ),
    )
    vat = PrimaryKeyRelatedField(
        queryset=Vat.objects.all(),
        label=_("VAT"),
        help_text=_("The id of the VAT rate (list_vat_rates)."),
    )
    price = _price_field(_("Price"), _("The price before VAT."))
    final_price = _price_field(
        _("Price to the shopper"),
        _("The price with VAT: what a shopper pays."),
    )

    def validate_translations(
        self, value: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if problem := missing_text(value, "name", _NAME_REQUIRED):
            raise serializers.ValidationError(problem, code="name_required")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        _check_price(attrs, attrs["vat"], Decimal(0))
        _check_sku(attrs, None)
        return attrs


def _product_field(help_text: Any) -> Any:
    return PrimaryKeyRelatedField(
        queryset=Product.objects.exclude_deleted(),
        label=_("Product"),
        help_text=help_text,
    )


class UpdateInactiveProductInputSerializer(_ProductFieldsSerializer):
    product = _product_field(_("The id of the product to change."))
    translations = _ProductTexts(
        required=False,
        label=_("Texts"),
        help_text=_(
            "The texts to change, by language code. A text left out stays as "
            "it is; a language the product lacks is added."
        ),
    )
    vat = PrimaryKeyRelatedField(
        queryset=Vat.objects.all(),
        required=False,
        label=_("VAT"),
        help_text=_("The id of the VAT rate (list_vat_rates)."),
    )
    price = _price_field(_("Price"), _("The price before VAT."), required=False)
    final_price = _price_field(
        _("Price to the shopper"),
        _("The price with VAT: what a shopper pays."),
        required=False,
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if len(attrs) == 1:
            raise serializers.ValidationError(
                _("Give at least one thing to change."), code="nothing_to_do"
            )
        product = attrs["product"]
        _check_names(attrs, product)
        _check_price(
            attrs, attrs.get("vat", product.vat), product.discount_percent
        )
        _check_sku(attrs, product)
        if product.has_no_identifiers and (
            attrs.get("gtin") or attrs.get("mpn")
        ):
            raise serializers.ValidationError(
                _("This product is marked as having no GTIN or MPN."),
                code="has_no_identifiers",
            )
        return attrs


def _check_names(attrs: dict[str, Any], product: Product) -> None:
    if problem := missing_text(
        attrs.get("translations", {}),
        "name",
        _NAME_REQUIRED,
        has=product.get_available_languages(),
    ):
        raise serializers.ValidationError(
            {"translations": problem}, code="name_required"
        )


class UpdateLiveProductInputSerializer(serializers.Serializer):
    product = _product_field(_("The id of the product to change."))
    translations = _ProductTexts(
        required=False,
        label=_("Texts"),
        help_text=_(
            "The texts to change, by language code. A text left out stays as "
            "it is; a language the product lacks is added."
        ),
    )
    category = PrimaryKeyRelatedField(
        queryset=ProductCategory.objects.all(),
        required=False,
        label=_("Category"),
        help_text=_("The id of the product's category."),
    )
    tags = BoundedListField(
        child=PrimaryKeyRelatedField(queryset=Tag.objects.all()),
        max_length=MAX_PRODUCT_TAGS,
        required=False,
        label=_("Tags"),
        help_text=_("The ids of the product's tags. Replaces the tags it has."),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if len(attrs) == 1:
            raise serializers.ValidationError(
                _("Give at least one thing to change."), code="nothing_to_do"
            )
        _check_names(attrs, attrs["product"])
        return attrs


class SetPriceInputSerializer(serializers.Serializer):
    product = _product_field(_("The id of the product to price."))
    price = _price_field(_("Price"), _("The price before VAT."))
    final_price = _price_field(
        _("Price to the shopper"),
        _(
            "The price with VAT and the product's own discount: what a "
            "shopper pays. It must match the price before VAT."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        product = attrs["product"]
        _check_price(attrs, product.vat, product.discount_percent)
        return attrs


class SetStockInputSerializer(serializers.Serializer):
    product = _product_field(_("The id of the product."))
    stock = serializers.IntegerField(
        min_value=0,
        max_value=MAX_STOCK,
        label=_("Stock"),
        help_text=_("The units in stock now, not a change to add."),
    )


class SetProductActiveInputSerializer(serializers.Serializer):
    product = _product_field(_("The id of the product."))
    active = serializers.BooleanField(
        label=_("Active"),
        help_text=_("True to put the product on sale, false to take it off."),
    )
