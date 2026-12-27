"""The table of ``docs/offered-prices.md`` about the row of an offer on the
product's page: the price with it, and the earlier price beside that, as the
API answers them.

One test per row, named as the row; the amounts are read from the page, so
neither can gain a case, or an amount, the other lacks.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import DEFAULT, patch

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
from product.enum.unit import NetQuantityUnit
from product.factories.category import ProductCategoryFactory
from product.models import Product, ProductOfferSpell
from promotion import offer_sync
from promotion.enum import PromotionTrigger
from promotion.factories.promotion import PromotionCodeFactory
from promotion.models import OfferPeriod, Promotion
from tests.utils.offer_shop import Shop

pytestmark = pytest.mark.django_db

#: What happens in the shop, and the promotion whose row is read.
type Steps = Callable[[Shop], Promotion]
CASES: dict[str, Steps] = {}


def case(name: str) -> Callable[[Steps], Steps]:
    def add(steps: Steps) -> Steps:
        CASES[name] = steps
        return steps

    return add


def _saves(promotion: Promotion, **changes: Any) -> None:
    for name, value in changes.items():
        setattr(promotion, name, value)
    promotion.save()


@case("code")
def _(shop):
    code = shop.code(20)
    shop.days(10)
    return code.promotion


@case("amount")
def _(shop):
    amount = shop.amount(5)
    shop.days(10)
    return amount


@case("ceiling")
def _(shop):
    code = shop.code(50, max_discount_amount=Money(3, "EUR"))
    shop.days(10)
    return code.promotion


@case("after-a-smaller-one")
def _(shop):
    first = shop.code(20).promotion
    shop.days(10)
    _saves(first, is_active=False)
    shop.days(7)
    return shop.code(25).promotion


@case("after-a-better-one")
def _(shop):
    first = shop.code(25).promotion
    shop.days(10)
    _saves(first, is_active=False)
    shop.days(7)
    return shop.code(20).promotion


@case("on-sale-for-20-days")
def _(shop):
    shop.pk = shop.makes().pk
    shop.days(20)
    code = shop.code(20)
    shop.days(5)
    return code.promotion


@case("from-two-pieces")
def _(shop):
    code = shop.code(20, min_quantity=2)
    shop.days(10)
    return code.promotion


@case("first-order")
def _(shop):
    code = shop.code(20, first_order_only=True)
    shop.days(10)
    return code.promotion


@case("a-minimum-it-does-not-meet")
def _(shop):
    code = shop.code(20, min_subtotal=Money(13, "EUR"))
    shop.days(10)
    return code.promotion


@case("a-minimum-it-meets")
def _(shop):
    code = shop.code(20, min_subtotal=Money(1, "EUR"))
    shop.days(10)
    return code.promotion


@case("renamed")
def _(shop):
    promotion = shop.code(20).promotion
    shop.days(5)
    _saves(promotion, name="Another name")
    shop.days(5)
    return promotion


@case("another-code")
def _(shop):
    code = shop.code(20)
    shop.days(5)
    PromotionCodeFactory(promotion=code.promotion)
    code.is_active = False
    code.save()
    shop.days(5)
    return code.promotion


@case("made-better")
def _(shop):
    promotion = shop.code(20).promotion
    shop.days(5)
    _saves(promotion, benefit_value=Decimal(25))
    shop.days(5)
    return promotion


@case("made-better-after-60-days")
def _(shop):
    promotion = shop.code(20).promotion
    shop.days(61)
    _saves(promotion, benefit_value=Decimal(25))
    shop.days(5)
    return promotion


@case("made-worse")
def _(shop):
    promotion = shop.code(25).promotion
    shop.days(5)
    _saves(promotion, benefit_value=Decimal(20))
    shop.days(5)
    return promotion


@case("made-worse-beside-a-better-one")
def _(shop):
    promotion = shop.code(25).promotion
    shop.days(3)
    shop.code(50)
    shop.days(2)
    _saves(promotion, benefit_value=Decimal(20))
    shop.days(5)
    return promotion


@case("made-automatic")
def _(shop):
    promotion = shop.code(
        20, "product", max_discount_amount=Money(5, "EUR")
    ).promotion
    shop.days(5)
    _saves(promotion, trigger=PromotionTrigger.AUTOMATIC)
    shop.days(5)
    return promotion


@case("switched-off-and-on")
def _(shop):
    promotion = shop.code(20).promotion
    shop.days(5)
    _saves(promotion, is_active=False)
    shop.days(3)
    _saves(promotion, is_active=True)
    shop.days(2)
    return promotion


@case("switched-off-and-on-beside-a-better-one")
def _(shop):
    promotion = shop.code(20).promotion
    shop.days(3)
    shop.code(50)
    shop.days(2)
    _saves(promotion, is_active=False)
    shop.days(3)
    _saves(promotion, is_active=True)
    shop.days(2)
    return promotion


@case("starts-later")
def _(shop):
    code = shop.code(20, starts_at=shop.now + 5 * shop.DAY)
    shop.days(10)
    return code.promotion


@case("added-to-its-list-later")
def _(shop):
    promotion = shop.code(20, "product", of=shop.makes()).promotion
    shop.days(3)
    shop.save(price=Decimal("8.00"))
    shop.days(2)
    promotion.products.add(shop.pk)
    shop.days(5)
    return promotion


@case("moved-into-its-category")
def _(shop):
    category = ProductCategoryFactory()
    promotion = shop.code(20, "category", of=category).promotion
    shop.days(3)
    shop.save(price=Decimal("8.00"))
    shop.days(2)
    shop.save(category=category)
    shop.days(5)
    return promotion


@case("page-price-rises")
def _(shop):
    code = shop.code(20)
    shop.days(5)
    shop.save(price=Decimal("11.00"))
    shop.days(5)
    return code.promotion


@case("page-price-falls")
def _(shop):
    code = shop.code(20)
    shop.days(5)
    shop.save(price=Decimal("9.00"))
    shop.days(5)
    return code.promotion


@case("already-reduced")
def _(shop):
    shop.save(discount_percent=Decimal(20))
    shop.days(5)
    code = shop.code(20)
    shop.days(5)
    return code.promotion


@case("beside-an-automatic-one-alone")
def _(shop):
    shop.percent(10)
    code = shop.code(20)
    shop.days(10)
    return code.promotion


@case("beside-an-automatic-one-together")
def _(shop):
    shop.percent(10, stackable=True)
    code = shop.code(20, stackable=True)
    shop.days(10)
    return code.promotion


@case("worth-less-than-the-page")
def _(shop):
    shop.percent(20)
    code = shop.code(10)
    shop.days(10)
    return code.promotion


@case("beside-a-better-code")
def _(shop):
    code = shop.code(10)
    shop.days(5)
    shop.code(20)
    shop.days(5)
    return code.promotion


@case("after-a-better-code-beside-it")
def _(shop):
    code = shop.code(10)
    shop.days(5)
    better = shop.code(20).promotion
    shop.days(3)
    _saves(better, is_active=False)
    shop.days(2)
    return code.promotion


def _the_process_dies_after_the_commit():
    """Neither the note of the change nor its run is left."""
    return patch.multiple(
        offer_sync, record_offer_periods=DEFAULT, _mark=DEFAULT
    )


def _cheaper_for_a_day_30_days_ago(shop: Shop) -> None:
    shop.save(price=Decimal("8.00"))
    shop.days(1)
    shop.save(price=Decimal("10.00"))
    shop.days(29)


@case("after-a-cheaper-day")
def _(shop):
    _cheaper_for_a_day_30_days_ago(shop)
    code = shop.code(20)
    shop.days(4)
    return code.promotion


@case("after-a-cheaper-day-found-by-a-run")
def _(shop):
    _cheaper_for_a_day_30_days_ago(shop)
    with _the_process_dies_after_the_commit():
        code = shop.code(20)
    shop.days(4)
    return code.promotion


@case("made-worse-beside-a-better-one-found-by-a-run")
def _(shop):
    promotion = shop.code(25).promotion
    shop.days(3)
    shop.code(50)
    shop.days(2)
    with _the_process_dies_after_the_commit():
        _saves(promotion, benefit_value=Decimal(20))
    shop.days(5)
    return promotion


@case("starts-after-a-run-found-it")
def _(shop):
    with _the_process_dies_after_the_commit():
        code = shop.code(20, starts_at=shop.now + timedelta(days=5))
    shop.days(3)
    shop.days(7)
    return code.promotion


@case("sold-out")
def _(shop):
    code = shop.code(20)
    shop.days(5)
    shop.save(stock=0)
    shop.days(5)
    return code.promotion


@case("sold-out-for-a-week")
def _(shop):
    code = shop.code(20)
    shop.days(2)
    shop.save(stock=0)
    shop.days(7)
    shop.save(stock=5)
    shop.days(1)
    return code.promotion


@case("sold-out-for-30-days")
def _(shop):
    code = shop.code(20)
    shop.days(2)
    shop.save(stock=0)
    shop.days(30)
    shop.save(stock=5)
    shop.days(1)
    return code.promotion


@case("wholesale")
def _(shop):
    code = shop.code(20)
    PriceListItemFactory(product=shop.product, net_price=Money(3, "EUR"))
    shop.days(10)
    return code.promotion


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


def _table() -> dict[str, tuple[str, str, str]]:
    page = (settings.BASE_DIR / "docs" / "offered-prices.md").read_text()
    header = "| Case | What happens |"
    table = page.partition(header)[2].partition("\n\n")[0]
    return {
        name: (price, earlier, percent)
        for name, price, earlier, percent in re.findall(
            r"^\| `([^`]+)` \|[^|]+\| ([^|]+) \| ([^|]+) \| ([^|]+) \|$",
            table,
            re.MULTILINE,
        )
    }


ROWS = _table()


def _answer(shop: Shop) -> list[dict[str, Any]]:
    response = APIClient().get(
        reverse(
            "promotion:promotion-product-list", kwargs={"product_id": shop.pk}
        )
    )
    assert response.status_code == 200
    return response.json()


def _row(shop: Shop, promotion: Promotion) -> tuple[str, str, str]:
    [row] = [row for row in _answer(shop) if row["id"] == promotion.pk]

    def amount(value: Any) -> str:
        return "none" if value is None else f"{Decimal(str(value)):.2f}"

    percent = row["announcedDiscountPercent"]
    return (
        amount(row["price"]),
        amount(row["priorPrice"]),
        "none" if percent is None else str(percent),
    )


def test_the_table_and_the_cases_are_the_same():
    assert ROWS.keys() == CASES.keys()


@pytest.mark.parametrize("name", CASES)
def test_the_case(shop, name):
    promotion = CASES[name](shop)

    assert _row(shop, promotion) == ROWS[name]


def test_the_price_is_the_lowest_one_recorded(shop):
    """The row and the record are worked out by one engine: with one offer,
    what the row says is what a later markdown is measured from."""
    promotion = shop.code(20).promotion
    shop.days(10)

    price, _earlier, _percent = _row(shop, promotion)

    assert price == str(shop.product.offer_spells.get().price.amount)


def test_an_offer_the_records_do_not_have_yet_announces_nothing(shop):
    """Nothing says since when it runs, and its own price is before it."""
    promotion = shop.code(20).promotion
    shop.days(10)
    OfferPeriod.objects.all().delete()

    assert _row(shop, promotion) == ("9.92", "none", "none")


def test_an_offer_no_record_has_announces_nothing(shop):
    """Neither since when it runs nor what it cost."""
    promotion = shop.code(20).promotion
    shop.passes(days=1)
    OfferPeriod.objects.all().delete()
    ProductOfferSpell.objects.all().delete()

    assert _row(shop, promotion) == ("9.92", "none", "none")


def test_the_price_per_unit_stands_beside_both_prices(shop):
    promotion = shop.code(20).promotion
    shop.days(10)
    assert _answer(shop)[0]["pricePerUnit"] is None
    Product.objects.filter(pk=shop.pk).update(
        net_quantity=Decimal(500), net_quantity_unit=NetQuantityUnit.MILLILITRE
    )

    [row] = _answer(shop)

    assert (row["id"], row["pricePerUnit"]) == (
        promotion.pk,
        {
            "amount": 19.84,
            "priorAmount": 24.8,
            "per": "l",
            "quantity": 500.0,
            "unit": "ml",
        },
    )


def test_an_offer_that_is_no_price_has_none_per_unit(shop):
    Product.objects.filter(pk=shop.pk).update(
        net_quantity=Decimal(500), net_quantity_unit=NetQuantityUnit.MILLILITRE
    )
    shop.code(20, min_quantity=2)

    [row] = _answer(shop)

    assert (row["price"], row["pricePerUnit"]) == (None, None)


def test_more_offers_cost_no_more_queries(shop):
    def queries() -> int:
        with CaptureQueriesContext(connection) as captured:
            _answer(shop)
        return len(captured)

    shop.code(20)
    shop.days(1)
    one = queries()
    for value in (5, 10, 15):
        shop.code(value)
    shop.days(1)

    assert queries() == one
