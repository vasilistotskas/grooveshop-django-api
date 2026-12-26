"""The table of ``docs/offered-prices.md`` about a lower price everybody was
offered that the page did not show: what the record says, and the earlier
price a later 50% markdown names.

One test per row, named as the row; the amounts are read from the page, so
neither can gain a case, or an amount, the other lacks.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from b2b.factories import PriceListItemFactory
from cart.factories import CartFactory, CartItemFactory
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.factories.variant_group import ProductVariantGroupFactory
from product.models import ProductCategory, ProductOfferSpell
from product.models.product import PRICING_DERIVED_FIELDS, Product
from product.tasks import reevaluate_price_episodes, sync_price_records
from promotion import offer_sync
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import (
    CartPromotionCode,
    Promotion,
    PromotionCode,
    PromotionRedemption,
)
from promotion.offers import scope_product_ids
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

OPENED = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


class Shop:
    """One product at 12.40, on sale for 60 days, and a clock."""

    def __init__(self) -> None:
        self.now = OPENED
        self.parent = ProductCategoryFactory()
        self.category = ProductCategoryFactory(parent=self.parent)
        self.vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        self.pk = 0

    def opens(self) -> None:
        self.pk = self.makes().pk

    def makes(self, **fields: Any) -> Product:
        return ProductFactory(
            **{
                "active": True,
                "category": self.category,
                "vat": self.vat,
                "price": Decimal("10.00"),
                "discount_percent": Decimal(0),
                "stock": 5,
                "num_images": 0,
                "num_reviews": 0,
                **fields,
            }
        )

    @property
    def product(self) -> Product:
        return Product._base_manager.get(pk=self.pk)

    def days(self, count: int) -> None:
        """Days pass, with the sweep of the windows and the nightly one."""
        self.now += timedelta(days=count)
        offer_sync.refresh_window_changes()
        reevaluate_price_episodes()

    def save(self, **changes: Any) -> None:
        product = self.product
        for name, value in changes.items():
            setattr(product, name, value)
        product.save(update_fields=list(changes))

    def runs(
        self,
        on: str = "",
        *,
        of: Product | None = None,
        without: ProductCategory | None = None,
        **fields: Any,
    ) -> Promotion:
        """An automatic promotion on the product (or another, *of*), on
        "category" or "parent", or on the whole order, switched on once its
        scope is set, as staff do in one save."""
        scope = {
            "": TargetScope.ORDER,
            "product": TargetScope.PRODUCTS,
        }.get(on, TargetScope.CATEGORIES)
        promotion = PromotionFactory(
            **{
                "trigger": PromotionTrigger.AUTOMATIC,
                "target_scope": scope,
                "benefit_type": BenefitType.PERCENTAGE,
                "is_active": False,
                **fields,
            }
        )
        if on == "product":
            promotion.products.set([of or self.product])
        elif on:
            promotion.categories.set([getattr(self, on)])
        if without:
            promotion.excluded_categories.set([without])
        promotion.is_active = True
        promotion.save()
        return promotion

    def percent(self, value: int, on: str = "", **fields: Any) -> Promotion:
        return self.runs(on, benefit_value=Decimal(value), **fields)

    def amount(
        self, value: int, on: str = "product", **fields: Any
    ) -> Promotion:
        return self.runs(
            on,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(value),
            **fields,
        )

    def code(
        self,
        value: int = 20,
        on: str = "",
        code: dict[str, Any] | None = None,
        **fields: Any,
    ) -> PromotionCode:
        promotion = self.percent(
            value, on, trigger=PromotionTrigger.CODE, **fields
        )
        return PromotionCodeFactory(promotion=promotion, **(code or {}))


type Steps = Callable[[Shop], None]
CASES: dict[str, Steps] = {}


def case(name: str) -> Callable[[Steps], Steps]:
    def add(steps: Steps) -> Steps:
        CASES[name] = steps
        return steps

    return add


def _ends(promotion: Promotion) -> None:
    promotion.is_active = False
    promotion.save()


@case("amount")
def _(shop):
    shop.amount(5)
    shop.days(10)


@case("amount-ended")
def _(shop):
    promotion = shop.amount(5)
    shop.days(10)
    _ends(promotion)
    shop.days(2)


@case("amount-long-ended")
def _(shop):
    promotion = shop.amount(5)
    shop.days(10)
    _ends(promotion)
    shop.days(31)


@case("amount-above-the-price")
def _(shop):
    shop.amount(20)
    shop.days(10)


@case("ceiling")
def _(shop):
    shop.percent(50, "product", max_discount_amount=Money(3, "EUR"))
    shop.days(10)


@case("ceiling-not-reached")
def _(shop):
    shop.percent(10, max_discount_amount=Money(3, "EUR"))
    shop.days(10)


@case("two-alone")
def _(shop):
    shop.amount(5)
    shop.amount(3)
    shop.days(10)


@case("two-together")
def _(shop):
    shop.amount(3, stackable=True)
    shop.amount(2, stackable=True)
    shop.days(10)


@case("amount-beside-shown-alone")
def _(shop):
    shop.percent(10)
    shop.amount(2)
    shop.days(10)


@case("amount-beside-shown-together")
def _(shop):
    shop.percent(10, stackable=True)
    shop.amount(2, stackable=True)
    shop.days(10)


@case("amount-worth-less-than-shown")
def _(shop):
    shop.percent(20)
    shop.amount(1)
    shop.days(10)


@case("amount-off-the-order")
def _(shop):
    shop.amount(5, "")
    shop.days(10)


@case("code")
def _(shop):
    shop.code(20)
    shop.days(10)


@case("code-amount")
def _(shop):
    PromotionCodeFactory(
        promotion=shop.amount(5, trigger=PromotionTrigger.CODE)
    )
    shop.days(10)


@case("code-beside-automatic-alone")
def _(shop):
    shop.percent(10)
    shop.code(20)
    shop.days(10)


@case("code-beside-automatic-together")
def _(shop):
    shop.percent(10, stackable=True)
    shop.code(20, stackable=True)
    shop.days(10)


@case("code-beside-amount-together")
def _(shop):
    shop.amount(1, stackable=True)
    shop.code(20, stackable=True)
    shop.days(10)


@case("code-worth-less-than-shown")
def _(shop):
    shop.percent(20)
    shop.code(10)
    shop.days(10)


@case("two-codes")
def _(shop):
    shop.code(10, stackable=True)
    shop.code(20, stackable=True)
    shop.days(10)


@case("on-its-category")
def _(shop):
    shop.code(20, "category")
    shop.days(10)


@case("on-a-parent-category")
def _(shop):
    shop.amount(5, "parent")
    shop.days(10)


@case("left-out-of-it")
def _(shop):
    shop.code(20, without=shop.category)
    shop.days(10)


@case("starts-later")
def _(shop):
    shop.code(20, starts_at=shop.now + timedelta(days=5))
    shop.days(4)
    assert not ProductOfferSpell.objects.exists()
    shop.days(1)
    assert shop.product.offer_spells.get().valid_from == shop.now
    shop.days(5)


@case("not-started")
def _(shop):
    shop.code(20, starts_at=shop.now + timedelta(days=30))
    shop.days(10)


@case("ended-by-its-date")
def _(shop):
    shop.code(20, ends_at=shop.now + timedelta(days=5))
    shop.days(10)
    assert shop.product.offer_spells.get().valid_to == shop.now


@case("switched-off-and-on")
def _(shop):
    promotion = shop.amount(5)
    shop.days(3)
    _ends(promotion)
    shop.days(3)
    promotion.is_active = True
    promotion.save()
    shop.days(4)
    assert shop.product.offer_spells.count() == 2


@case("code-withdrawn")
def _(shop):
    code = shop.code(20)
    shop.days(10)
    code.is_active = False
    code.save()
    assert shop.product.offer_spells.get().valid_to == shop.now
    shop.days(31)


@case("code-used-up")
def _(shop):
    code = shop.code(20, code={"usage_limit": 2})
    shop.days(3)
    for _use in range(2):
        PromotionRedemption.objects.create(
            promotion=code.promotion, code=code, amount=Money(1, "EUR")
        )
    assert shop.product.offer_spells.get().valid_to == shop.now
    shop.days(7)


@case("personal-code")
def _(shop):
    shop.code(20, code={"assigned_to": UserAccountFactory(num_addresses=0)})
    shop.days(10)


@case("single-use-code")
def _(shop):
    shop.code(20, code={"usage_limit": 1})
    shop.days(10)


@case("minimum-amount")
def _(shop):
    shop.code(20, min_subtotal=Money(1, "EUR"))
    shop.days(10)


@case("minimum-quantity")
def _(shop):
    shop.amount(5, min_quantity=2)
    shop.days(10)


@case("minimum-of-one-piece")
def _(shop):
    shop.amount(5, min_quantity=1)
    shop.days(10)


@case("first-order")
def _(shop):
    shop.code(20, first_order_only=True)
    shop.days(10)


@case("once-per-customer")
def _(shop):
    shop.code(20, usage_limit_per_customer=1)
    shop.days(10)


@case("deal-on-a-basket")
def _(shop):
    shop.runs(
        benefit_type=BenefitType.BXGY,
        buy_quantity=1,
        get_quantity=1,
        get_discount_percent=Decimal(100),
    )
    shop.runs(benefit_type=BenefitType.FREE_SHIPPING)
    shop.days(10)


@case("sold-out-meanwhile")
def _(shop):
    shop.save(stock=0)
    promotion = shop.amount(5)
    shop.days(5)
    _ends(promotion)
    shop.save(stock=5)
    shop.days(5)


@case("off-sale-during-it")
def _(shop):
    promotion = shop.amount(5)
    shop.days(5)
    shop.save(active=False)
    assert shop.product.offer_spells.get().valid_to == shop.now
    shop.days(5)
    _ends(promotion)
    shop.save(active=True)


@case("vat-rate-changed")
def _(shop):
    shop.code(20)
    shop.days(5)
    shop.vat.value = Decimal(14)
    shop.vat.save()
    sync_price_records([shop.pk])
    shop.days(5)


@case("wholesale")
def _(shop):
    PriceListItemFactory(product=shop.product, net_price=Money(3, "EUR"))
    shop.days(10)


@case("another-variant")
def _(shop):
    group = ProductVariantGroupFactory()
    shop.save(variant_group=group)
    sibling = shop.makes(variant_group=group)
    shop.amount(5, of=sibling)
    shop.days(10)
    assert sibling.offer_spells.get().price == Money("7.40", "EUR")


@case("free-product")
def _(shop):
    shop.save(price=Decimal(0))
    shop.code(20)
    shop.days(10)


@case("already-reduced")
def _(shop):
    shop.save(discount_percent=Decimal(20))
    shop.days(5)
    shop.code(20)
    shop.days(5)
    assert shop.product.prior_price == Decimal("12.40")


@case("reduced-while-it-runs")
def _(shop):
    shop.code(20)
    shop.days(10)
    shop.save(discount_percent=Decimal(10))
    # 11.16 is above what everybody could pay the day before.
    assert shop.product.prior_price is None
    shop.days(1)


@case("code-made-automatic")
def _(shop):
    code = shop.code(20)
    shop.days(10)
    code.promotion.trigger = PromotionTrigger.AUTOMATIC
    code.promotion.save()
    assert shop.product.effective_price == Decimal("9.92")
    assert shop.product.prior_price is None
    _ends(code.promotion)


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
def shop():
    shop = Shop()
    with patch("django.utils.timezone.now", side_effect=lambda: shop.now):
        shop.opens()
        shop.days(60)
        yield shop


def _rows() -> dict[str, tuple[str, str, str, str]]:
    page = (settings.BASE_DIR / "docs" / "offered-prices.md").read_text()
    header = "| Case | What everybody is offered |"
    table = page.partition(header)[2].partition("\n\n")[0]
    return {
        name: (offered, now, earlier, percent)
        for name, offered, now, earlier, percent in re.findall(
            r"^\| `([^`]+)` \|[^|]+\| ([^|]+) \| ([^|]+) \| ([^|]+) \| ([^|]+) \|$",
            table,
            re.MULTILINE,
        )
    }


ROWS = _rows()


def _amount(value: Any) -> str:
    return "none" if value is None else f"{Decimal(str(value)):.2f}"


def test_the_table_and_the_cases_are_the_same():
    assert ROWS.keys() == CASES.keys()


@pytest.mark.parametrize("name", CASES)
def test_the_case(shop, name):
    CASES[name](shop)
    lowest = min(
        shop.product.offer_spells.values_list("price", flat=True), default=None
    )

    shop.save(discount_percent=Decimal(50))

    product = shop.product
    percent = product.announced_discount_percent
    assert (
        _amount(lowest),
        _amount(product.effective_price),
        _amount(product.announced_prior_price),
        "none" if percent is None else str(percent),
    ) == ROWS[name]


class TestNothingShoppersSeeMoves:
    def test_the_page_and_the_index_stay_as_they_are(self, shop):
        before = shop.product
        shop.code(20)
        ProductOfferSpell.objects.all().delete()

        with (
            patch("product.pricing.service.mark_surface_stale") as purged,
            patch("product.signals.reindex_products_by_pk") as reindexed,
        ):
            moved = offer_sync.refresh_catalogue()

        assert shop.product.offer_spells.get().price == Money("9.92", "EUR")
        assert (moved, purged.called, reindexed.called) == (0, False, False)
        after = shop.product
        assert [getattr(after, name) for name in PRICING_DERIVED_FIELDS] == [
            getattr(before, name) for name in PRICING_DERIVED_FIELDS
        ]
        assert shop.product.price_spells.count() == 1

    def test_the_public_history_does_not_show_it(self, shop):
        shop.code(20)
        shop.days(5)

        body = (
            APIClient()
            .get(reverse("product-price-history", args=[shop.pk]))
            .json()
        )

        assert [spell["price"] for spell in body["spells"]] == [12.4]


def test_a_run_that_finds_the_price_recorded_writes_nothing(shop):
    shop.code(20)
    rows = list(shop.product.offer_spells.values())
    shop.days(3)

    assert list(shop.product.offer_spells.values()) == rows


def test_switching_promotions_off_ends_it(shop, monkeypatch):
    shop.code(20)
    shop.days(3)
    monkeypatch.setattr(PromotionEngine, "is_enabled", lambda: False)

    reevaluate_price_episodes()

    assert shop.product.offer_spells.get().valid_to == shop.now


def test_what_is_recorded_is_what_a_cart_with_the_code_pays(shop):
    shop.percent(10, stackable=True)
    code = shop.code(20, stackable=True)
    product = shop.product
    cart = CartFactory(user=None)
    cart.items.all().delete()
    CartItemFactory(cart=cart, product=product, quantity=1)
    CartPromotionCode.objects.create(cart=cart, code=code)

    taken_off = PromotionEngine.evaluate(cart).discount_total.amount

    [row] = [row for row in product.offer_spells.all() if not row.valid_to]
    assert product.final_price.amount - taken_off == row.price.amount
    assert row.price.amount == Decimal("8.68")


def test_the_products_of_a_promotion_are_found_without_the_others(shop):
    """One read with an OR over names and categories goes through the whole
    catalogue: each is read by its own index."""
    promotion = shop.amount(5)
    promotion.categories.set([shop.category])

    with CaptureQueriesContext(connection) as queries:
        found = scope_product_ids([promotion.pk])

    assert found == {shop.pk}
    assert [query["sql"] for query in queries if " OR " in query["sql"]] == []
