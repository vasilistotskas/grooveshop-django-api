"""An order-wide percentage in the price of a product, held against carts.

A page never shows less than a cart charges for that line, whatever else the
cart holds (``docs/promotions.md``). Each row runs a 10% off the whole order beside one other automatic
promotion, and a cart with two products: A, which only the order-wide one
covers, and B, which the other one covers too. Both cost 12.40.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from django.core.cache import cache
from django.urls import reverse
from extra_settings.models import Setting
from rest_framework.test import APIClient

from cart.factories import CartFactory, CartItemFactory
from product.factories import ProductFactory
from product.models.product import Product
from product.pricing.service import sync_product_prices
from promotion import offer_sync
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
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
            ("11.16", "6.20"),
            ("11.16", "6.20"),
            id="neither-combines",
        ),
        pytest.param(
            True,
            {**HALF, "stackable": False},
            1,
            ("11.16", "6.20"),
            ("11.16", "6.20"),
            id="only-the-order-wide-one-combines",
        ),
        pytest.param(
            False,
            {**HALF, "stackable": True},
            1,
            ("11.16", "6.20"),
            ("11.16", "6.20"),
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
            ("11.16", "11.16"),
            ("11.16", "12.40"),
            id="buy-one-get-one",
        ),
        pytest.param(
            False,
            {**HALF, "stackable": False, "min_quantity": 5},
            1,
            ("11.16", "11.16"),
            ("11.16", "11.16"),
            id="condition-not-met",
        ),
        pytest.param(
            False,
            {**HALF, "stackable": False, "min_quantity": 5},
            5,
            ("11.16", "11.16"),
            ("11.16", "31.00"),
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


def test_of_two_order_wide_ones_that_do_not_combine_the_better_shows(products):
    _ten_off_the_order()
    _ten_off_the_order(benefit_value=Decimal(20))
    sync_product_prices(product.pk for product in products)

    assert _shown(products[0]) == Decimal("9.92")
    assert _charged(products, 1) == [Decimal("9.92"), Decimal("9.92")]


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


def test_a_run_killed_after_its_prices_leaves_them_to_be_reindexed(
    products, monkeypatch, django_capture_on_commit_callbacks
):
    """The next run finds the prices in line, so it could not tell which
    ones the search still has wrong."""

    class Killed(BaseException):
        pass

    def killed(**kwargs):
        raise Killed

    _ten_off_the_order()
    offer_sync.settle_marks(offer_sync.claim_pending())
    Product.objects.update(effective_price=Decimal("12.40"))
    with monkeypatch.context() as patched:
        patched.setattr(offer_sync, "queue_refresh", killed)
        with pytest.raises(Killed):
            offer_sync.refresh_catalogue()

    assert set(Product.objects.values_list("effective_price", flat=True)) == {
        Decimal("11.16")
    }
    assert offer_sync.refresh_catalogue() == 0

    reindexed: set[int] = set()
    monkeypatch.setattr(
        offer_sync.product_signals,
        "reindex_products_by_pk",
        lambda ids: reindexed.update(ids) or 0,
    )
    with django_capture_on_commit_callbacks(execute=True):
        offer_sync.refresh_window_changes()

    assert reindexed == {product.pk for product in products}


def test_a_run_settles_only_the_catalogue_marks_it_claimed(
    monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr(offer_sync, "dispatch_on_commit", lambda *a, **kw: None)

    def claimed() -> offer_sync.ClaimedMarks:
        with django_capture_on_commit_callbacks(execute=True):
            offer_sync.queue_refresh(whole_catalogue=True)
        return offer_sync.claim_pending()

    first, second = claimed(), claimed()

    offer_sync.settle_marks(first)

    # The second run was killed: what it had to do comes back.
    assert second.whole_catalogue()
    assert offer_sync.claim_pending().whole_catalogue()
