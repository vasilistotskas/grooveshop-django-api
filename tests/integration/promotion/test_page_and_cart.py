"""A product page never shows less than any cart charges for that line.

Random automatic promotions of every kind, over random carts of the same
products: the price of the page is the recorded one
(``Product.effective_price``), the cart is evaluated as checkout does.
"""

from __future__ import annotations

import random
from decimal import Decimal
from unittest.mock import patch

import pytest
from djmoney.money import Money

from cart.factories import CartFactory, CartItemFactory
from product.factories import ProductFactory
from product.models.product import Product
from product.pricing.service import sync_product_prices
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
from vat.models import Vat

pytestmark = pytest.mark.django_db

PERCENTS = [5, 10, 15, 20, 25, 33, 50]


def _promotion(rng: random.Random, products: list[Product]) -> Promotion:
    kind = rng.choice(["percent"] * 4 + ["ceiling", "amount", "bxgy"])
    fields = {
        "trigger": PromotionTrigger.AUTOMATIC,
        "target_scope": rng.choice([TargetScope.PRODUCTS] * 2 + ["ORDER"]),
        "stackable": rng.random() < 0.4,
        "priority": rng.randint(0, 3),
        "benefit_type": BenefitType.PERCENTAGE,
        "benefit_value": Decimal(rng.choice(PERCENTS)),
        "exclude_discounted_products": rng.random() < 0.2,
    }
    if kind == "ceiling":
        fields["max_discount_amount"] = Money(rng.randint(1, 12), "EUR")
    elif kind == "amount":
        fields["benefit_type"] = BenefitType.FIXED_AMOUNT
        fields["benefit_value"] = Decimal(rng.randint(100, 1500)) / 100
    elif kind == "bxgy":
        fields |= {
            "benefit_type": BenefitType.BXGY,
            "buy_quantity": rng.randint(1, 2),
            "get_quantity": 1,
            "get_discount_percent": Decimal(rng.choice([50, 100])),
        }
    if rng.random() < 0.3:
        fields["min_quantity"] = rng.randint(2, 4)
    promotion = PromotionFactory(**fields)
    promotion.products.set(rng.sample(products, rng.randint(1, len(products))))
    if rng.random() < 0.2:
        promotion.excluded_products.set([rng.choice(products)])
    return promotion


@pytest.mark.parametrize("seed", range(6))
def test_no_cart_charges_a_line_more_than_its_page_says(seed):
    rng = random.Random(seed)
    vats = [
        Vat.objects.get_or_create(value=Decimal(rate))[0] for rate in (24, 13)
    ]
    on = {"PROMOTIONS_ENABLED": True}
    reduced = 0
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: on.get(key, default),
    ):
        products = [
            ProductFactory(
                price=Decimal(rng.randint(5, 4000)) / 100,
                discount_percent=Decimal(rng.choice([0, 0, 10])),
                vat=rng.choice(vats),
                stock=50,
                active=True,
                num_images=0,
                num_reviews=0,
            )
            for _ in range(4)
        ]
        for _ in range(4):
            for _ in range(rng.randint(1, 5)):
                _promotion(rng, products)
            sync_product_prices(product.pk for product in products)
            shown = dict(Product.objects.values_list("pk", "effective_price"))
            reduced += any(
                shown[product.pk] != product.final_price.amount
                for product in products
            )
            for _ in range(4):
                cart = CartFactory(is_guest=True)
                cart.items.all().delete()
                lines = [
                    CartItemFactory(
                        cart=cart, product=product, quantity=rng.randint(1, 4)
                    )
                    for product in rng.sample(products, rng.randint(1, 4))
                ]
                off = PromotionEngine.evaluate(cart).line_discounts
                for line in lines:
                    price = shown[line.product_id]
                    assert price is not None
                    charged = line.total_price.amount - off.get(
                        line.pk, Decimal(0)
                    )
                    assert 0 <= charged <= line.quantity * price, (
                        list(Promotion.objects.values()),
                        line.quantity,
                        price,
                        charged,
                    )
            Promotion.objects.all().delete()
    assert reduced
