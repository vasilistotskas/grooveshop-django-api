"""The table of ``docs/offered-prices.md`` about the row of an offer on the
product's page: the price with it, and the earlier price beside that, as the
API answers them.

One test per row, named as the row; the amounts are read from the page, so
neither can gain a case, or an amount, the other lacks.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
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
from cart.factories import CartFactory, CartItemFactory
from product.enum.unit import NetQuantityUnit
from product.factories.category import ProductCategoryFactory
from product.models import Product, ProductOfferSpell
from promotion import offer_sync
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories.promotion import PromotionCodeFactory
from promotion.models import CartPromotionCode, OfferPeriod, Promotion
from promotion.product_offers import MAX_PRODUCT_OFFERS
from tests.utils.offer_shop import PRICE_TABLES, Shop, a_run_ends_after_reading
from vat.models import Vat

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
    shop.passes(minutes=1)
    code = shop.code(20)
    shop.days(10)
    return code.promotion


@case("beside-an-automatic-one-together")
def _(shop):
    shop.percent(10, stackable=True)
    shop.passes(minutes=1)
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


def _no_worker_comes():
    """The changes are noted, and no run records them."""
    return patch.object(offer_sync, "_mark")


@case("the-better-code-beside-it")
def _(shop):
    shop.code(10)
    shop.days(5)
    better = shop.code(20)
    shop.days(5)
    return better.promotion


@case("begun-before-the-run")
def _(shop):
    with _no_worker_comes():
        code = shop.code(20)
    shop.passes(minutes=1)
    return code.promotion


@case("another-code-before-the-run")
def _(shop):
    with _no_worker_comes():
        first = shop.code(20).promotion
        shop.passes(minutes=1)
        _saves(first, is_active=False)
        shop.passes(minutes=1)
        code = shop.code(10)
    shop.passes(minutes=1)
    return code.promotion


@case("rate-rises-before-the-run")
def _(shop):
    code = shop.code(20)
    shop.days(5)
    Vat.objects.filter(value=Decimal(30)).delete()
    with patch("product.tasks.sync_price_records.apply_async"):
        shop.vat.value = Decimal(30)
        shop.vat.save()
    shop.passes(minutes=1)
    return code.promotion


@case("found-by-another-change")
def _(shop):
    other = shop.code(5, min_quantity=2).promotion
    _cheaper_for_a_day_30_days_ago(shop)
    with _the_process_dies_after_the_commit():
        code = shop.code(20)
    shop.passes(days=4)
    _saves(other, priority=7)
    return code.promotion


@case("resumed-and-lost")
def _(shop):
    promotion = shop.code(20).promotion
    shop.days(5)
    _saves(promotion, is_active=False)
    shop.passes(minutes=1)
    with _the_process_dies_after_the_commit():
        _saves(promotion, is_active=True)
    shop.passes(minutes=1)
    return promotion


@case("earned-after-a-rise")
def _(shop):
    code = shop.code(20, min_subtotal=Money(13, "EUR"))
    shop.save(price=Decimal("9.00"))
    shop.days(5)
    shop.save(price=Decimal("11.00"))
    shop.days(5)
    return code.promotion


@case("not-on-a-markdown")
def _(shop):
    shop.save(discount_percent=Decimal(10))
    code = shop.code(20, exclude_discounted_products=True)
    shop.days(5)
    shop.save(discount_percent=Decimal(0))
    shop.days(5)
    return code.promotion


@case("dearer-beside-a-free-one")
def _(shop):
    code = shop.code(20)
    shop.days(2)
    shop.code(100)
    shop.days(3)
    shop.save(price=Decimal("11.00"))
    shop.days(5)
    return code.promotion


def _begun_while_sold_out(shop: Shop, *, days_before: int) -> Promotion:
    shop.save(stock=0)
    shop.days(days_before)
    code = shop.code(20)
    shop.days(2)
    shop.save(stock=5)
    shop.days(3)
    return code.promotion


@case("begun-while-sold-out-for-long")
def _(shop):
    return _begun_while_sold_out(shop, days_before=29)


@case("begun-while-sold-out")
def _(shop):
    return _begun_while_sold_out(shop, days_before=8)


@case("tied-with-an-automatic-one")
def _(shop):
    shop.percent(20, priority=5)
    code = shop.code(20, priority=1)
    shop.days(10)
    return code.promotion


def _off_the_order(shop: Shop, value: int, **fields: Any) -> Promotion:
    return shop.runs(
        benefit_type=BenefitType.FIXED_AMOUNT,
        benefit_value=Decimal(value),
        **fields,
    )


@case("beside-an-amount-off-the-order")
def _(shop):
    _off_the_order(shop, 2, stackable=True)
    code = shop.code(20, stackable=True)
    shop.days(10)
    return code.promotion


@case("amount-off-the-order")
def _(shop):
    amount = _off_the_order(shop, 5)
    shop.days(10)
    return amount


@case("free-shipping")
def _(shop):
    return shop.runs(
        benefit_type=BenefitType.FREE_SHIPPING, benefit_value=Decimal(0)
    )


@case("amount-beaten-by-the-page")
def _(shop):
    shop.percent(20)
    amount = shop.amount(1)
    shop.days(10)
    return amount


@case("sold-out-from-two-pieces")
def _(shop):
    code = shop.code(20, min_quantity=2)
    shop.save(stock=0)
    return code.promotion


@case("moved-to-another-category")
def _(shop):
    code = shop.code(20)
    shop.days(5)
    shop.save(category=ProductCategoryFactory())
    shop.days(5)
    return code.promotion


@case("once-per-customer")
def _(shop):
    code = shop.code(20, usage_limit_per_customer=1)
    shop.days(10)
    return code.promotion


@case("free-product")
def _(shop):
    shop.save(price=Decimal(0))
    code = shop.code(20)
    shop.days(10)
    return code.promotion


@case("less-than-a-cent")
def _(shop):
    shop.save(price=Decimal("0.10"))
    code = shop.code(1)
    shop.days(10)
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


def _table() -> dict[str, tuple[str, ...]]:
    page = (settings.BASE_DIR / "docs" / "offered-prices.md").read_text()
    header = "| Case | What happens |"
    table = page.partition(header)[2].partition("\n\n")[0]
    return {
        name: tuple(answer)
        for name, *answer in re.findall(
            r"^\| `([^`]+)` \|[^|]+\| `([^`]+)` \| ([^|]+) \| ([^|]+) \| ([^|]+) \|$",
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


def _row(shop: Shop, promotion: Promotion) -> tuple[str, ...]:
    [row] = [row for row in _answer(shop) if row["id"] == promotion.pk]

    def amount(value: Any) -> str:
        return "none" if value is None else f"{Decimal(str(value)):.2f}"

    percent = row["announcedDiscountPercent"]
    return (
        row["standing"],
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

    _standing, price, _earlier, _percent = _row(shop, promotion)

    assert price == str(shop.product.offer_spells.get().price.amount)


def _beside_a_code_at_half(shop: Shop) -> Promotion:
    promotion = shop.code(20).promotion
    shop.days(5)
    shop.half_with_a_code_for_ten_minutes()
    return promotion


def _after_a_page_at_half(shop: Shop) -> Promotion:
    shop.half_for_ten_minutes()
    with _no_worker_comes():
        promotion = shop.code(20).promotion
    shop.passes(minutes=1)
    return promotion


@pytest.mark.parametrize("table", PRICE_TABLES)
@pytest.mark.parametrize(
    "steps", [_beside_a_code_at_half, _after_a_page_at_half]
)
def test_a_run_that_ends_while_a_request_reads_hides_no_price(
    shop, steps, table
):
    promotion = steps(shop)

    before = _row(shop, promotion)
    with a_run_ends_after_reading(table):
        meanwhile = _row(shop, promotion)

    after = _row(shop, promotion)
    assert (before, meanwhile, after) == (
        ("PRICE", "9.92", "none", "none"),
    ) * 3


class TestUntilWhenARowHolds:
    """``validUntil``: the first end among the promotions it rests on."""

    @staticmethod
    def _of(shop: Shop, promotion: Promotion) -> tuple[Any, ...]:
        [row] = [row for row in _answer(shop) if row["id"] == promotion.pk]
        return tuple(
            value and datetime.fromisoformat(value) - shop.now
            for value in (row["validUntil"], row["endsAt"])
        )

    def test_a_promotion_in_the_price_that_has_no_row_ends_first(self, shop):
        automatic = shop.percent(
            10, stackable=True, ends_at=shop.now + timedelta(days=2)
        )
        promotion = shop.code(20, stackable=True).promotion
        shop.days(1)

        assert automatic.pk not in [row["id"] for row in _answer(shop)]
        assert _row(shop, promotion)[1] == "8.68"
        assert self._of(shop, promotion) == (timedelta(days=1), None)

        # That very moment, before any run.
        shop.passes(days=1)

        assert _row(shop, promotion)[1] == "9.92"
        assert self._of(shop, promotion) == (None, None)

    def test_its_own_end_when_that_comes_first(self, shop):
        shop.percent(10, stackable=True, ends_at=shop.now + timedelta(days=9))
        promotion = shop.code(
            20, stackable=True, ends_at=shop.now + timedelta(days=3)
        ).promotion
        shop.days(1)

        assert self._of(shop, promotion) == (timedelta(days=2),) * 2

    def test_the_end_of_the_offer_that_beats_it(self, shop):
        shop.percent(20, ends_at=shop.now + timedelta(days=2))
        promotion = shop.code(10).promotion
        shop.days(1)

        assert _row(shop, promotion)[0] == "OUTDONE"
        assert self._of(shop, promotion) == (timedelta(days=1), None)

    def test_its_own_end_before_that_of_the_offer_that_beats_it(self, shop):
        shop.percent(20, ends_at=shop.now + timedelta(days=9))
        promotion = shop.code(
            10, ends_at=shop.now + timedelta(days=3)
        ).promotion
        shop.days(1)

        assert _row(shop, promotion)[0] == "OUTDONE"
        assert self._of(shop, promotion) == (timedelta(days=2),) * 2

    def test_one_its_cart_does_not_get_is_no_matter(self, shop):
        shop.percent(10, ends_at=shop.now + timedelta(days=2))
        promotion = shop.code(20).promotion
        shop.days(1)

        assert _row(shop, promotion)[:2] == ("PRICE", "9.92")
        assert self._of(shop, promotion) == (None, None)

    @pytest.mark.parametrize(
        ("fields", "stock", "standing"),
        [
            ({"min_quantity": 2}, 5, "TERMS"),
            ({}, 0, "UNAVAILABLE"),
        ],
    )
    def test_a_row_that_says_no_price_rests_on_itself(
        self, shop, fields, stock, standing
    ):
        shop.percent(10, ends_at=shop.now + timedelta(days=2))
        promotion = shop.code(
            20, ends_at=shop.now + timedelta(days=4), **fields
        ).promotion
        shop.save(stock=stock)
        shop.days(1)

        assert _row(shop, promotion)[0] == standing
        assert self._of(shop, promotion) == (timedelta(days=3),) * 2


def test_an_offer_no_record_has_announces_nothing(shop):
    """Neither since when it runs nor what it cost."""
    promotion = shop.code(20).promotion
    shop.passes(days=1)
    OfferPeriod.objects.all().delete()
    ProductOfferSpell.objects.all().delete()

    assert _row(shop, promotion) == (
        "PRICE",
        "9.92",
        "none",
        "none",
    )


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


def test_the_checkout_gives_what_the_rows_say(shop):
    """Each code on a cart of one piece: what it pays, or that it is refused."""
    shop.percent(10, stackable=True)
    _off_the_order(shop, 2, stackable=True)
    codes = {
        code.promotion_id: code
        for code in (
            shop.code(20, stackable=True),
            shop.code(5),
            shop.code(50, max_discount_amount=Money(3, "EUR")),
            shop.code(40),
        )
    }
    shop.days(1)

    for row in _answer(shop):
        if row["id"] not in codes:
            continue
        cart = CartFactory(user=None)
        cart.items.all().delete()
        CartItemFactory(cart=cart, product=shop.product, quantity=1)
        CartPromotionCode.objects.filter(cart=cart).delete()
        CartPromotionCode.objects.create(cart=cart, code=codes[row["id"]])
        result = PromotionEngine.evaluate(cart)
        refused = [code for code, _reason in result.rejected]
        pays = shop.product.final_price.amount - result.discount_total.amount

        assert (row["standing"] == "OUTDONE") == bool(refused), row
        if not refused:
            assert Decimal(str(row["price"])) == pays


def test_only_the_rows_there_are_are_priced(shop):
    for value in range(1, MAX_PRODUCT_OFFERS + 4):
        shop.code(value)
    shop.days(1)

    with patch.object(
        PromotionEngine,
        "single_unit_carts",
        side_effect=PromotionEngine.single_unit_carts,
    ) as carts:
        rows = _answer(shop)

    assert len(rows) == MAX_PRODUCT_OFFERS
    [call] = carts.call_args_list
    assert [promotion.pk for promotion, _code in call.args[0]] == [
        row["id"] for row in rows
    ]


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
