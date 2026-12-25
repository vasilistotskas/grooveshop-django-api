"""What a promotion needs before it can be switched on.

``Promotion.clean`` checks its values and dates on every save; these checks
need its relations and codes too, and only stop switching it on: a draft may
be saved without them. The admin form, the bulk action and the AI app's
action all ask here.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise

from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.models import Promotion


def activation_problems(
    *,
    trigger: str,
    target_scope: str,
    benefit_type: str,
    products: int,
    categories: int,
    reward_products: int,
    has_code: bool,
) -> dict[str, StrOrPromise]:
    """What is missing, by the field to fix; empty when it can be on."""
    problems: dict[str, StrOrPromise] = {}
    if target_scope == TargetScope.PRODUCTS and not products:
        problems["products"] = _(
            "A promotion for specific products names at least one."
        )
    if target_scope == TargetScope.CATEGORIES and not categories:
        problems["categories"] = _(
            "A promotion for specific categories names at least one."
        )
    if benefit_type == BenefitType.FREE_GIFT and reward_products != 1:
        problems["get_products"] = _(
            "A free gift promotion names exactly one gift product."
        )
    if trigger == PromotionTrigger.CODE and not has_code:
        problems["trigger"] = _(
            "A coupon promotion needs an active code before it is switched on."
        )
    return problems


def problems_of(promotion: Promotion) -> dict[str, StrOrPromise]:
    """:func:`activation_problems` of a saved promotion, as stored."""
    return activation_problems(
        trigger=promotion.trigger,
        target_scope=promotion.target_scope,
        benefit_type=promotion.benefit_type,
        products=promotion.products.count(),
        categories=promotion.categories.count(),
        reward_products=promotion.get_products.count(),
        has_code=promotion.codes.filter(is_active=True).exists(),
    )
