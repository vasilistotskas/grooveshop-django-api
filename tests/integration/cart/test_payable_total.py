"""``CartSerializer.payable_total``: the cart's items total after live
promotions, clamped to zero, read-only."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import settings
from django.urls import reverse
from djmoney.money import Money
from rest_framework.test import APIClient

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from cart.serializers.cart import CartSerializer
from product.factories.product import ProductFactory
from promotion.engine.results import AppliedPromotion, CartDiscountResult
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionFactory
from user.factories.account import UserAccountFactory
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _promotions_on():
    def _get(key, default=None):
        return {"PROMOTIONS_ENABLED": True}.get(key, default)

    with patch("extra_settings.models.Setting.get", side_effect=_get):
        yield


def _product(price: str):
    return ProductFactory(
        stock=10,
        price=Money(Decimal(price), settings.DEFAULT_CURRENCY),
        discount_percent=Decimal(0),
        vat=VatFactory(value=0),
        active=True,
        num_images=0,
        num_reviews=0,
    )


def test_payable_total_is_read_only():
    field = CartSerializer().fields["payable_total"]
    assert field.read_only is True


def test_empty_cart_payable_total_is_zero():
    user = UserAccountFactory(num_addresses=0)
    CartFactory(user=user, num_cart_items=0)
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(reverse("cart-detail"))

    assert response.status_code == 200, response.content
    assert Decimal(str(response.data["payable_total"])) == Decimal(0)


def test_cart_payable_total_without_promotions_equals_total_price():
    user = UserAccountFactory(num_addresses=0)
    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=_product("25.50"), quantity=2)
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(reverse("cart-detail"))

    assert response.status_code == 200, response.content
    assert Decimal(str(response.data["total_price"])) == Decimal("51.00")
    assert Decimal(str(response.data["promotion_discount"])) == Decimal(0)
    assert Decimal(str(response.data["payable_total"])) == Decimal("51.00")


def test_cart_payable_total_subtracts_promotion_discount():
    user = UserAccountFactory(num_addresses=0)
    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=_product("45.00"), quantity=1)
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FIXED_AMOUNT,
        benefit_value=Decimal("6.00"),
    )
    client = APIClient()
    client.force_authenticate(user=user)

    response = client.get(reverse("cart-detail"))

    assert response.status_code == 200, response.content
    assert Decimal(str(response.data["total_price"])) == Decimal("45.00")
    assert Decimal(str(response.data["promotion_discount"])) == Decimal("6.00")
    assert Decimal(str(response.data["payable_total"])) == Decimal("39.00")


def test_cart_payable_total_clamps_to_zero_when_discount_exceeds_total():
    user = UserAccountFactory(num_addresses=0)
    cart = CartFactory(user=user, num_cart_items=0)
    CartItemFactory(cart=cart, product=_product("10.00"), quantity=1)
    promo = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FIXED_AMOUNT,
        benefit_value=Decimal("25.00"),
    )
    oversized = CartDiscountResult(
        applied=[
            AppliedPromotion(
                promotion=promo,
                code=None,
                amount=Money("25.00", settings.DEFAULT_CURRENCY),
            )
        ]
    )
    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        "cart.serializers.cart.PromotionEngine.evaluate",
        return_value=oversized,
    ):
        response = client.get(reverse("cart-detail"))

    assert response.status_code == 200, response.content
    assert Decimal(str(response.data["payable_total"])) == Decimal(0)
