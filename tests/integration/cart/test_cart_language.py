"""Every answer that carries the cart names things in the language of the
request, whichever call it answers."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient

from cart.factories import CartItemFactory
from cart.models import Cart
from product.factories import ProductFactory
from product.models.product import Product
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

NAMES = {"el": "Προστατευτικό οθόνης", "en": "Screen protector"}


def _named(row: Product | Promotion) -> None:
    for language, name in NAMES.items():
        row.set_current_language(language)
        row.name = name
    row.save()


@pytest.fixture
def cart() -> Cart:
    """A case, and the offer of a protector at half price beside it."""
    cache.clear()
    switch_store_settings(
        CART_ENABLED=True, CATALOGUE_ENABLED=True, PROMOTIONS_ENABLED=True
    )
    case, reward = ProductFactory.create_batch(
        2, active=True, stock=9, num_images=0, num_reviews=0
    )
    _named(reward)
    promotion = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.BXGY,
        buy_quantity=1,
        get_quantity=1,
        get_discount_percent=Decimal(50),
        target_scope=TargetScope.PRODUCTS,
    )
    promotion.products.set([case])
    promotion.get_products.set([reward])
    _named(promotion)
    cart = Cart.objects.create()
    CartItemFactory(cart=cart, product=case, quantity=1)
    return cart


def _read(client, cart):
    return client.get(reverse("cart-detail")).json()


def _add(client, cart):
    body = {"product": cart.items.get().product_id, "quantity": 1}
    return client.post(reverse("cart-item-list"), body, format="json").json()[
        "cart"
    ]


def _change(method):
    def change(client, cart):
        url = reverse("cart-item-detail", args=[cart.items.get().pk])
        return getattr(client, method)(
            url, {"quantity": 2}, format="json"
        ).json()["cart"]

    return change


def _drop_coupon(client, cart):
    return client.delete(reverse("cart-coupon")).json()


@pytest.mark.parametrize("language", ["en", "el"])
@pytest.mark.parametrize(
    "call",
    [_read, _add, _change("put"), _change("patch"), _drop_coupon],
    ids=["read", "add", "put", "patch", "coupon"],
)
def test_the_offer_and_its_reward_are_named_in_it(cart, call, language):
    client = APIClient(
        headers={"X-Cart-Id": str(cart.uuid), "X-Language": language}
    )

    [offer] = call(client, cart)["promotionNearMiss"]

    assert offer["name"] == NAMES[language]
    assert [row["name"] for row in offer["rewardProducts"]] == [NAMES[language]]


def test_a_named_language_parameter_still_decides(cart):
    client = APIClient(
        headers={"X-Cart-Id": str(cart.uuid), "X-Language": "el"}
    )

    answer = client.get(reverse("cart-detail"), {"languageCode": "en"}).json()

    [offer] = answer["promotionNearMiss"]
    assert [row["name"] for row in offer["rewardProducts"]] == [NAMES["en"]]
