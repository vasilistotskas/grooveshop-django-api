"""The store's promotions, as an AI app reads them.

A personal code names a customer (``PromotionCode.assigned_to``,
``assigned_to_email``): only how many there are is answered, never whose.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from agent.actions.names import translated
from agent.actions.paging import PageInputSerializer, page, paged
from agent.actions.registry import Action
from agent.enum import Tier
from agent.staff import SCOPE_STAFF_PROMOTIONS_READ
from product.models.product import Product
from promotion.enum import PromotionState
from promotion.models.promotion import Promotion

VIEW_PERMISSION = "promotion.view_promotion"

#: A code no customer is named on.
_PUBLIC = Q(assigned_to__isnull=True, assigned_to_email="")


class PromotionRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    translations = translated(Promotion, ("name",))
    state = serializers.ChoiceField(choices=PromotionState.choices)
    trigger = serializers.CharField()
    benefit_type = serializers.CharField()
    benefit_value = serializers.DecimalField(max_digits=11, decimal_places=2)
    target_scope = serializers.CharField()
    is_active = serializers.BooleanField()
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()


class PromotionCodeSerializer(serializers.Serializer):
    code = serializers.CharField()
    usage_limit = serializers.IntegerField()
    is_active = serializers.BooleanField()


class _Ids(serializers.Serializer):
    """The first ids of a long list, at most the list limit, and how many
    there are."""

    ids = serializers.ListField(child=serializers.IntegerField())
    count = serializers.IntegerField()


def _ids(related: QuerySet) -> dict[str, Any]:
    """Ids only: a promotion can name thousands of products. A deleted
    product is left out, as no read finds it."""
    if related.model is Product:
        related = related.filter(is_deleted=False)
    ids = related.order_by("pk").values_list("pk", flat=True)
    return _Ids(
        {"ids": ids[: settings.STAFF_AGENT_LIST_LIMIT], "count": ids.count()}
    ).data


class PromotionDetailSerializer(PromotionRowSerializer):
    translations = translated(Promotion, ("name", "description"))
    # Methods named apart: a method ``get_products`` would shadow the field
    # of that name.
    products = serializers.SerializerMethodField(method_name="product_ids")
    categories = serializers.SerializerMethodField(method_name="category_ids")
    excluded_products = serializers.SerializerMethodField(
        method_name="excluded_product_ids"
    )
    excluded_categories = serializers.SerializerMethodField(
        method_name="excluded_category_ids"
    )
    get_products = serializers.SerializerMethodField(
        method_name="reward_product_ids"
    )
    exclude_discounted_products = serializers.BooleanField()
    min_quantity = serializers.IntegerField()
    buy_quantity = serializers.IntegerField()
    get_quantity = serializers.IntegerField()
    get_discount_percent = serializers.DecimalField(
        max_digits=5, decimal_places=2
    )
    min_subtotal = serializers.DecimalField(
        source="min_subtotal.amount",
        max_digits=11,
        decimal_places=2,
        allow_null=True,
        default=None,
    )
    max_discount_amount = serializers.DecimalField(
        source="max_discount_amount.amount",
        max_digits=11,
        decimal_places=2,
        allow_null=True,
        default=None,
    )
    first_order_only = serializers.BooleanField()
    stackable = serializers.BooleanField()
    priority = serializers.IntegerField()
    usage_limit_total = serializers.IntegerField()
    usage_limit_per_customer = serializers.IntegerField()
    codes = serializers.SerializerMethodField(
        help_text="Codes no customer is named on, the newest first, at "
        "most the list limit."
    )
    code_count = serializers.SerializerMethodField(
        help_text="Every code no customer is named on."
    )
    personal_code_count = serializers.SerializerMethodField(
        help_text="Codes reserved for one customer each."
    )

    def product_ids(self, promotion: Promotion) -> dict[str, Any]:
        return _ids(promotion.products.all())

    def category_ids(self, promotion: Promotion) -> dict[str, Any]:
        return _ids(promotion.categories.all())

    def excluded_product_ids(self, promotion: Promotion) -> dict[str, Any]:
        return _ids(promotion.excluded_products.all())

    def excluded_category_ids(self, promotion: Promotion) -> dict[str, Any]:
        return _ids(promotion.excluded_categories.all())

    def reward_product_ids(self, promotion: Promotion) -> dict[str, Any]:
        return _ids(promotion.get_products.all())

    def get_codes(self, promotion: Promotion) -> list[dict[str, Any]]:
        codes = promotion.codes.filter(_PUBLIC).order_by("-created_at", "-id")
        return [
            PromotionCodeSerializer(code).data
            for code in codes[: settings.STAFF_AGENT_LIST_LIMIT]
        ]

    def get_code_count(self, promotion: Promotion) -> int:
        return promotion.codes.filter(_PUBLIC).count()

    def get_personal_code_count(self, promotion: Promotion) -> int:
        return promotion.codes.exclude(_PUBLIC).count()


class GetPromotionInputSerializer(serializers.Serializer):
    promotion = PrimaryKeyRelatedField(
        queryset=Promotion.objects.all(),
        help_text=_("The id of the promotion to read."),
    )


def list_promotions(user: Any, data: dict[str, Any]) -> dict[str, Any]:
    rows = Promotion.objects.prefetch_related("translations").order_by(
        "-created_at", "-id"
    )
    return page(rows, data)


def get_promotion(user: Any, data: dict[str, Any]) -> Promotion:
    return data["promotion"]


LIST_PROMOTIONS = Action(
    name="list_promotions",
    title=_("List promotions"),
    description=_(
        "Lists the store's promotions, newest first, with their state "
        "(draft, scheduled, live or ended) and what they give. Read one in "
        "full with get_promotion."
    ),
    scope=SCOPE_STAFF_PROMOTIONS_READ,
    permission=VIEW_PERMISSION,
    tier=Tier.A,
    input_serializer=PageInputSerializer,
    output_serializer=paged(PromotionRowSerializer),
    run=list_promotions,
    features=("promotions",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

GET_PROMOTION = Action(
    name="get_promotion",
    title=_("Read a promotion"),
    description=_(
        "Reads one promotion: its texts, state, benefit, what it applies to, "
        "its conditions and limits, and its coupon codes. Each list of "
        "products or categories gives its first ids and their count; codes "
        "are the newest ones, codeCount says how many there are in all. Codes "
        "reserved for a customer are only counted."
    ),
    scope=SCOPE_STAFF_PROMOTIONS_READ,
    permission=VIEW_PERMISSION,
    tier=Tier.A,
    input_serializer=GetPromotionInputSerializer,
    output_serializer=PromotionDetailSerializer,
    run=get_promotion,
    features=("promotions",),
    read_only=True,
    destructive_hint=False,
    idempotent_hint=True,
)

ACTIONS: tuple[Action, ...] = (LIST_PROMOTIONS, GET_PROMOTION)
