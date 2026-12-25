"""An order-wide percentage in the price of a product, held against carts.

A page may show more than a cart charges, never less, whatever else the cart
holds. Each row runs a 10% off the whole order beside one other automatic
promotion, and a cart with two products: A, which only the order-wide one
covers, and B, which the other one covers too. Both cost 12.40.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from extra_settings.models import Setting
from rest_framework.test import APIClient

from cart.factories import CartFactory, CartItemFactory
from product.factories import ProductFactory
from product.models.product import Product
from product.pricing.service import sync_product_prices
from promotion import offer_sync
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.stacking import can_displace
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
from promotion.tasks import reindex_offer_products_task
from vat.models import Vat

pytestmark = pytest.mark.django_db

HALF = {
    "target_scope": TargetScope.PRODUCTS,
    "benefit_type": BenefitType.PERCENTAGE,
    "benefit_value": Decimal(50),
}
ONE_FREE = {
    "target_scope": TargetScope.PRODUCTS,
    "benefit_type": BenefitType.BXGY,
    "buy_quantity": 1,
    "get_quantity": 1,
}


@pytest.fixture(autouse=True)
def promotions_on(monkeypatch):
    original = Setting.get.__func__

    def _get(cls, key, default=None):
        if key == "PROMOTIONS_ENABLED":
            return True
        return original(cls, key, default)

    monkeypatch.setattr(Setting, "get", classmethod(_get))
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def products() -> list[Product]:
    vat = Vat.objects.get_or_create(value=Decimal(24))[0]
    return [
        ProductFactory(
            active=True,
            vat=vat,
            price=Decimal("10.00"),
            discount_percent=Decimal(0),
            stock=50,
            num_images=0,
            num_reviews=0,
        )
        for _ in "AB"
    ]


def _automatic(**fields: Any) -> Promotion:
    return PromotionFactory(trigger=PromotionTrigger.AUTOMATIC, **fields)


def _ten_off_the_order(**fields: Any) -> Promotion:
    return _automatic(
        **{
            "target_scope": TargetScope.ORDER,
            "benefit_type": BenefitType.PERCENTAGE,
            "benefit_value": Decimal(10),
            **fields,
        }
    )


def _shown(product: Product) -> Decimal:
    price = (
        APIClient()
        .get(reverse("product-detail", args=[product.pk]))
        .json()["effectivePrice"]
    )
    return Decimal(str(price)).quantize(Decimal("0.01"))


def _charged(products: list[Product], b_units: int) -> list[Decimal]:
    """What a cart charges for one A and for *b_units* of B."""
    cart = CartFactory(is_guest=True)
    cart.items.all().delete()
    lines = [
        CartItemFactory(cart=cart, product=product, quantity=quantity)
        for product, quantity in zip(products, (1, b_units), strict=True)
    ]
    taken_off = PromotionEngine.evaluate(cart).line_discounts
    return [
        line.total_price.amount - taken_off.get(line.pk, Decimal(0))
        for line in lines
    ]


@pytest.mark.parametrize(
    ("order_stacks", "other", "b_units", "shown", "charged"),
    [
        pytest.param(
            False, None, 1, ("11.16", "11.16"), ("11.16", "11.16"), id="alone"
        ),
        pytest.param(
            False,
            {**HALF, "stackable": False},
            1,
            ("12.40", "6.20"),
            ("12.40", "6.20"),
            id="neither-combines",
        ),
        pytest.param(
            True,
            {**HALF, "stackable": False},
            1,
            ("12.40", "6.20"),
            ("12.40", "6.20"),
            id="only-the-order-wide-one-combines",
        ),
        pytest.param(
            False,
            {**HALF, "stackable": True},
            1,
            ("12.40", "6.20"),
            ("12.40", "6.20"),
            id="only-the-other-combines",
        ),
        pytest.param(
            True,
            {**HALF, "stackable": True},
            1,
            ("11.16", "4.96"),
            ("11.16", "4.96"),
            id="both-combine",
        ),
        pytest.param(
            False,
            {**ONE_FREE, "stackable": False},
            2,
            ("12.40", "12.40"),
            ("12.40", "12.40"),
            id="buy-one-get-one",
        ),
        # Its condition is not met here, so this cart pays less than shown;
        # another cart meets it.
        pytest.param(
            False,
            {**HALF, "stackable": False, "min_quantity": 5},
            1,
            ("12.40", "12.40"),
            ("11.16", "11.16"),
            id="condition-not-met",
        ),
        pytest.param(
            False,
            {**HALF, "stackable": False, "min_quantity": 5},
            5,
            ("12.40", "12.40"),
            ("12.40", "31.00"),
            id="condition-met",
        ),
        pytest.param(
            False,
            {
                "target_scope": TargetScope.PRODUCTS,
                "benefit_type": BenefitType.FREE_SHIPPING,
                "stackable": False,
            },
            1,
            ("11.16", "11.16"),
            ("11.16", "11.16"),
            id="free-shipping",
        ),
        pytest.param(
            False,
            {
                "target_scope": TargetScope.PRODUCTS,
                "benefit_type": BenefitType.FREE_GIFT,
                "stackable": False,
            },
            1,
            ("11.16", "11.16"),
            ("11.16", "11.16"),
            id="free-gift",
        ),
    ],
)
def test_the_page_never_shows_less_than_the_cart_charges(
    products, order_stacks, other, b_units, shown, charged
):
    _ten_off_the_order(stackable=order_stacks)
    if other is not None:
        rival = _automatic(**other)
        rival.products.set([products[1]])
        if other["benefit_type"] == BenefitType.FREE_GIFT:
            rival.get_products.set([products[0]])
    sync_product_prices(product.pk for product in products)

    assert tuple(str(_shown(product)) for product in products) == shown
    assert tuple(map(str, _charged(products, b_units))) == charged


def test_two_order_wide_ones_that_do_not_combine_leave_each_other_out(products):
    _ten_off_the_order()
    _ten_off_the_order(benefit_value=Decimal(20))
    sync_product_prices(product.pk for product in products)

    # The cart always gives the 20%: the page shows more, never less.
    assert _shown(products[0]) == Decimal("12.40")
    assert _charged(products, 1) == [Decimal("9.92"), Decimal("9.92")]


@pytest.mark.parametrize(
    ("ours", "theirs", "displaced"),
    [
        (False, False, True),
        (True, False, True),
        (False, True, True),
        (True, True, False),
    ],
)
def test_can_displace_is_the_engines_answer(ours, theirs, displaced):
    assert (
        can_displace(
            _ten_off_the_order(stackable=ours),
            _automatic(**HALF, stackable=theirs),
        )
        is displaced
    )


class TestAnotherPromotionMovesEveryPrice:
    """The other promotion names B; A's price moves too."""

    @pytest.fixture
    def rival(self, products) -> Promotion:
        _ten_off_the_order()
        assert _shown(products[0]) == Decimal("11.16")
        rival = _automatic(**HALF, stackable=False)
        rival.products.set([products[1]])
        return rival

    def test_as_it_starts(self, products, rival):
        assert _shown(products[0]) == Decimal("12.40")

    def test_as_it_is_switched_off(self, products, rival):
        rival.is_active = False
        rival.save()

        assert _shown(products[0]) == Decimal("11.16")

    def test_as_it_is_deleted(self, products, rival):
        with patch.object(reindex_offer_products_task, "apply_async"):
            rival.delete()
        reindex_offer_products_task()

        assert _shown(products[0]) == Decimal("11.16")

    def test_as_its_window_closes(self, products, rival):
        now = timezone.now()
        Promotion.objects.filter(pk=rival.pk).update(ends_at=now)
        offer_sync.refresh_window_changes(now + timedelta(seconds=1))

        assert _shown(products[0]) == Decimal("11.16")


def test_only_products_on_offer_themselves_are_listed_as_on_offer(products):
    half_off, marked_down = products
    plain = ProductFactory(active=True, discount_percent=Decimal(0))
    Product.objects.filter(pk=marked_down.pk).update(
        discount_percent=Decimal(5)
    )
    _ten_off_the_order()
    _automatic(**HALF).products.set([half_off])

    def listed(**query: str) -> set[int]:
        body = APIClient().get(reverse("product-list"), query).json()
        return {row["id"] for row in body["results"]}

    assert listed(onOffer="true") == {half_off.pk, marked_down.pk}
    assert listed(onOffer="false") == {plain.pk}
