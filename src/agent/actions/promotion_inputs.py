"""What the promotion actions take."""

from __future__ import annotations

from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.inputs import BoundedListField, missing_text, texts_input
from product.models.category import ProductCategory
from product.models.product import Product
from promotion.activation import problems_of
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.models.code import PromotionCode
from promotion.models.promotion import Promotion

#: The most products or categories one call names in one list.
MAX_PROMOTION_ITEMS = 100

PROMOTION_TEXTS = ("name", "description")
_PromotionTexts = texts_input(Promotion, PROMOTION_TEXTS)

_NAME_REQUIRED = _("A name is required.")


def _ids(queryset: Any, label: Any, help_text: Any) -> serializers.Field:
    return BoundedListField(
        child=PrimaryKeyRelatedField(queryset=queryset),
        max_length=MAX_PROMOTION_ITEMS,
        required=False,
        label=label,
        help_text=help_text,
    )


def _amount(label: Any, help_text: Any, **kwargs: Any) -> serializers.Field:
    return serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        min_value=0,
        required=False,
        label=label,
        help_text=help_text,
        **kwargs,
    )


def _count(label: Any, help_text: Any, minimum: int = 1) -> serializers.Field:
    return serializers.IntegerField(
        min_value=minimum,
        max_value=2_147_483_647,
        required=False,
        label=label,
        help_text=help_text,
    )


class _PromotionFieldsSerializer(serializers.Serializer):
    benefit_value = _amount(
        _("Benefit Value"),
        _("Percent off, or the amount off in EUR."),
    )
    target_scope = serializers.ChoiceField(
        choices=TargetScope.choices,
        required=False,
        label=_("Target Scope"),
        help_text=_("The whole order, specific products or categories."),
    )
    products = _ids(
        Product.objects.exclude_deleted(),
        _("Products"),
        _("Product ids, for the specific-products scope."),
    )
    categories = _ids(
        ProductCategory.objects.all(),
        _("Categories"),
        _("Category ids, for the specific-categories scope."),
    )
    excluded_products = _ids(
        Product.objects.exclude_deleted(),
        _("Excluded Products"),
        _("Product ids it never discounts."),
    )
    excluded_categories = _ids(
        ProductCategory.objects.all(),
        _("Excluded Categories"),
        _("Category ids it never discounts."),
    )
    get_products = _ids(
        Product.objects.exclude_deleted(),
        _("Reward Products"),
        _("Buy-X-get-Y rewards, or the one free gift."),
    )
    exclude_discounted_products = serializers.BooleanField(
        required=False,
        label=_("Exclude Already-discounted Products"),
        help_text=_("Skip products with their own markdown."),
    )
    min_quantity = _count(
        _("Minimum Quantity"), _("Fewest eligible units in the cart.")
    )
    buy_quantity = _count(_("Buy Quantity"), _("Units to buy (BXGY)."))
    get_quantity = _count(
        _("Get Quantity"), _("Units rewarded (BXGY or free gift).")
    )
    get_discount_percent = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=0,
        max_value=100,
        required=False,
        label=_("Get Discount Percent"),
        help_text=_("Discount on the rewarded units, 100 is free (BXGY)."),
    )
    min_subtotal = _amount(
        _("Minimum Subtotal"), _("Cart total, VAT included, required.")
    )
    max_discount_amount = _amount(
        _("Maximum Discount Amount"), _("Ceiling of one discount.")
    )
    first_order_only = serializers.BooleanField(
        required=False,
        label=_("First Order Only"),
        help_text=_("Only for a customer's first order."),
    )
    stackable = serializers.BooleanField(
        required=False,
        label=_("Stackable"),
        help_text=_(
            "Combines with other stackable promotions on the same product. "
            "Otherwise each product gets the one that saves the customer "
            "most."
        ),
    )
    priority = _count(
        _("Priority"), _("Lower applies first among stackable ones."), 0
    )
    usage_limit_total = _count(
        _("Total Usage Limit"), _("Most orders that may use it.")
    )
    usage_limit_per_customer = _count(
        _("Per-customer Usage Limit"), _("Most orders per customer.")
    )
    starts_at = serializers.DateTimeField(
        required=False,
        label=_("Starts At"),
        help_text=_("When it starts (ISO 8601 with its offset)."),
    )
    ends_at = serializers.DateTimeField(
        required=False,
        label=_("Ends At"),
        help_text=_("When it ends (ISO 8601 with its offset)."),
    )
    code = serializers.CharField(
        max_length=40,
        required=False,
        label=_("Code"),
        help_text=_("A coupon code to add, stored in capitals."),
    )

    def validate_code(self, value: str) -> str:
        code = value.strip().upper()
        if PromotionCode.objects.filter(code=code).exists():
            raise serializers.ValidationError(
                _("This code is taken."), code="unique"
            )
        return code


class CreatePromotionInputSerializer(_PromotionFieldsSerializer):
    translations = _PromotionTexts(
        label=_("Texts"),
        help_text=_("Name and description by language code."),
    )
    trigger = serializers.ChoiceField(
        choices=PromotionTrigger.choices,
        label=_("Trigger"),
        help_text=_("Applied automatically, or with a coupon code."),
    )
    benefit_type = serializers.ChoiceField(
        choices=BenefitType.choices,
        label=_("Benefit Type"),
        help_text=_("What it gives."),
    )

    def validate_translations(
        self, value: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        if problem := missing_text(value, "name", _NAME_REQUIRED):
            raise serializers.ValidationError(problem, code="name_required")
        return value


def _promotion_field(help_text: Any) -> serializers.Field:
    return PrimaryKeyRelatedField(
        queryset=Promotion.objects.all(),
        label=_("Promotion"),
        help_text=help_text,
    )


class UpdateInactivePromotionInputSerializer(_PromotionFieldsSerializer):
    promotion = _promotion_field(_("The id of the promotion to change."))
    translations = _PromotionTexts(
        required=False,
        label=_("Texts"),
        help_text=_("Texts to change, by language code."),
    )
    trigger = serializers.ChoiceField(
        choices=PromotionTrigger.choices,
        required=False,
        label=_("Trigger"),
        help_text=_("Applied automatically, or with a coupon code."),
    )
    benefit_type = serializers.ChoiceField(
        choices=BenefitType.choices,
        required=False,
        label=_("Benefit Type"),
        help_text=_("What it gives."),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if len(attrs) == 1:
            raise serializers.ValidationError(
                _("Give at least one thing to change."), code="nothing_to_do"
            )
        if problem := missing_text(
            attrs.get("translations", {}),
            "name",
            _NAME_REQUIRED,
            has=attrs["promotion"].get_available_languages(),
        ):
            raise serializers.ValidationError(
                {"translations": problem}, code="name_required"
            )
        return attrs


class SetPromotionActiveInputSerializer(serializers.Serializer):
    promotion = _promotion_field(_("The id of the promotion."))
    active = serializers.BooleanField(
        label=_("Active"),
        help_text=_("True to switch it on, false to switch it off."),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["active"] and (problems := problems_of(attrs["promotion"])):
            raise serializers.ValidationError(
                {"active": list(problems.values())}, code="incomplete"
            )
        return attrs
