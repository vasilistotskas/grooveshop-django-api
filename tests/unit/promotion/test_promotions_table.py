"""The cases of ``docs/promotions.md``: what several promotions take off a
cart, line by line.

One test per row, named as the row; the amounts are read from the page, so
neither can say what the other does not.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any, cast
from unittest.mock import patch

import pytest
from django.conf import settings
from djmoney.money import Money

from b2b.factories import CustomerGroupFactory
from b2b.services import B2BPricingContext
from cart.factories import CartFactory, CartItemFactory
from product.factories import ProductFactory
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import (
    BenefitType,
    CouponRejectionReason,
    PromotionTrigger,
    TargetScope,
)
from promotion.factories.promotion import PromotionCodeFactory, PromotionFactory
from promotion.models import (
    CartPromotionCode,
    Promotion,
    PromotionRedemption,
)
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

NAMES = "ABC"


class Shop:
    def __init__(self) -> None:
        self.user = UserAccountFactory(num_addresses=0)
        vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        self.products = {
            name: ProductFactory(
                price=Decimal("10.00"),
                discount_percent=Decimal(0),
                vat=vat,
                stock=50,
                active=True,
                num_images=0,
                num_reviews=0,
            )
            for name in NAMES
        }
        self.cart = CartFactory(user=self.user)
        self.cart.items.all().delete()
        self.lines: dict[int, str] = {}
        self.refused: list[str] = []

    def runs(self, on: str = "", **fields: Any) -> Promotion:
        """An automatic promotion on the named products, or on the order."""
        promotion = PromotionFactory(
            **{
                "trigger": PromotionTrigger.AUTOMATIC,
                "target_scope": (
                    TargetScope.PRODUCTS if on else TargetScope.ORDER
                ),
                "benefit_type": BenefitType.PERCENTAGE,
                "stackable": False,
                **fields,
            }
        )
        promotion.products.set(self.products[name] for name in on)
        return promotion

    def percent(self, value: int, on: str = "", **fields: Any) -> Promotion:
        return self.runs(on, benefit_value=Decimal(value), **fields)

    def amount(self, value: int, on: str = "", **fields: Any) -> Promotion:
        return self.runs(
            on,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(value),
            **fields,
        )

    def buy_one(self, name: str, get: str = "", percent: int = 100) -> None:
        promotion = self.runs(
            name,
            benefit_type=BenefitType.BXGY,
            buy_quantity=1,
            get_quantity=1,
            get_discount_percent=Decimal(percent),
        )
        promotion.get_products.set(self.products[reward] for reward in get)

    def code(self, promotion: Promotion) -> None:
        promotion.trigger = PromotionTrigger.CODE
        promotion.save()
        code = PromotionCodeFactory(promotion=promotion)
        CartPromotionCode.objects.create(cart=self.cart, code=code)

    def holds(self, **quantities: int) -> None:
        for name, quantity in quantities.items():
            line = CartItemFactory(
                cart=self.cart, product=self.products[name], quantity=quantity
            )
            self.lines[line.pk] = name


type Steps = Callable[[Shop], None]
CASES: dict[str, Steps] = {}


def case(name: str) -> Callable[[Steps], Steps]:
    def add(steps: Steps) -> Steps:
        CASES[name] = steps
        return steps

    return add


@case("two-products")
def _(shop):
    shop.percent(20, "A")
    shop.percent(50, "B")
    shop.holds(A=1, B=1)


@case("same-product")
def _(shop):
    shop.percent(20, "A")
    shop.percent(50, "A")
    shop.holds(A=1)


def _two_that_combine(shop: Shop) -> None:
    shop.percent(20, "A", stackable=True)
    shop.percent(10, "A", stackable=True)
    shop.holds(A=1)


CASES["both-combine"] = _two_that_combine


@case("combining-beat-one")
def _(shop):
    _two_that_combine(shop)
    shop.percent(25, "A")


@case("one-beats-combining")
def _(shop):
    _two_that_combine(shop)
    shop.percent(40, "A")


@case("combining-order-wide")
def _(shop):
    shop.percent(20, "A", stackable=True)
    shop.percent(10, stackable=True)
    shop.percent(25, "A")
    shop.holds(A=1, B=1)


@case("order-wide-and-product")
def _(shop):
    shop.percent(10)
    shop.percent(50, "B")
    shop.holds(A=1, B=1)


@case("two-order-wide")
def _(shop):
    shop.percent(10)
    shop.percent(20)
    shop.holds(A=1, B=1)


@case("amount-and-product")
def _(shop):
    shop.amount(5)
    shop.percent(50, "B")
    shop.holds(A=1, B=1)


@case("amount-worth-less")
def _(shop):
    shop.amount(5)
    shop.percent(50, "B")
    shop.holds(B=1)


@case("amount-worth-more")
def _(shop):
    shop.amount(8)
    shop.percent(50, "B")
    shop.holds(B=1)


@case("two-amounts")
def _(shop):
    shop.amount(5)
    shop.amount(8)
    shop.holds(A=1, B=1)


@case("amount-over-order-wide")
def _(shop):
    shop.percent(10)
    shop.amount(8)
    shop.holds(A=1, B=1)


@case("amount-under-order-wide")
def _(shop):
    shop.percent(10)
    shop.amount(2)
    shop.holds(A=1, B=1)


@case("combining-amount-under-order-wide")
def _(shop):
    shop.percent(10)
    shop.amount(8, stackable=True)
    shop.holds(A=1, B=1)


@case("combining-amounts")
def _(shop):
    shop.amount(10, "AB", stackable=True)
    shop.amount(10, "A", stackable=True)
    shop.holds(A=1, B=1)


@case("combining-amount-and-product")
def _(shop):
    shop.amount(5, stackable=True)
    shop.percent(50, "B")
    shop.holds(A=1, B=1)


@case("amount-on-products")
def _(shop):
    shop.amount(6, "AB")
    shop.percent(20, "A")
    shop.holds(A=1, B=1)


@case("ceiling")
def _(shop):
    shop.percent(50, max_discount_amount=Money(5, "EUR"))
    shop.percent(20, "A")
    shop.holds(A=1, B=1)


@case("ceiling-not-reached")
def _(shop):
    shop.percent(10, max_discount_amount=Money(5, "EUR"))
    shop.percent(20, "A")
    shop.holds(A=1, B=1)


@case("amount-in-full")
def _(shop):
    shop.amount(5)
    shop.percent(20, "A")
    shop.percent(50, "B")
    shop.holds(A=1, B=1, C=1)


@case("buy-one-get-one")
def _(shop):
    shop.buy_one("B")
    shop.percent(20, "A")
    shop.holds(A=1, B=2)


@case("buy-one-get-one-anywhere")
def _(shop):
    shop.buy_one("")
    shop.amount(5)
    shop.holds(A=1, B=1)


@case("bought-keeps-its-own")
def _(shop):
    shop.buy_one("A", get="B", percent=50)
    shop.percent(20, "A")
    shop.holds(A=1, B=1)


@case("better-than-the-free-one")
def _(shop):
    shop.buy_one("B")
    shop.percent(60, "B")
    shop.holds(B=2)


@case("code-beside-a-product")
def _(shop):
    shop.code(shop.percent(25))
    shop.percent(50, "B")
    shop.holds(A=1, B=1)


@case("code-refused")
def _(shop):
    shop.code(shop.percent(25))
    shop.percent(50, "B")
    shop.holds(B=1)
    shop.refused = [str(CouponRejectionReason.COMBINATION_DISALLOWED)]


@case("code-worth-less")
def _(shop):
    shop.code(shop.amount(1))
    shop.percent(20)
    shop.holds(A=1, B=1)
    shop.refused = [str(CouponRejectionReason.COMBINATION_DISALLOWED)]


@case("code-that-saves-nothing")
def _(shop):
    shop.code(shop.percent(10, "A", stackable=True))
    shop.percent(100, "A", stackable=True)
    shop.holds(A=1)
    shop.refused = [str(CouponRejectionReason.COMBINATION_DISALLOWED)]


@case("code-that-would-cost-more")
def _(shop):
    shop.amount(8)
    shop.percent(50, "A")
    shop.code(shop.percent(55))
    shop.holds(A=1, B=1)
    shop.refused = [str(CouponRejectionReason.COMBINATION_DISALLOWED)]


@case("condition-not-met")
def _(shop):
    shop.percent(50, "B", min_quantity=5)
    shop.percent(10)
    shop.holds(A=1, B=1)


@case("condition-met")
def _(shop):
    shop.percent(50, "B", min_quantity=5)
    shop.percent(10)
    shop.holds(A=1, B=5)


@case("minimum-counts-everything")
def _(shop):
    shop.percent(10, min_subtotal=Money(20, "EUR"))
    shop.percent(50, "B")
    shop.holds(A=1, B=1)


@case("limit-used-up")
def _(shop):
    limited = shop.percent(50, "B", usage_limit_per_customer=1)
    PromotionRedemption.objects.create(
        promotion=limited, user=shop.user, amount=Money(1, "EUR")
    )
    shop.percent(10)
    shop.holds(A=1, B=1)


@case("gift-and-shipping")
def _(shop):
    gift = shop.runs(benefit_type=BenefitType.FREE_GIFT)
    gift.get_products.set([shop.products["C"]])
    shop.runs(benefit_type=BenefitType.FREE_SHIPPING)
    shop.percent(10)
    shop.holds(A=1)


@case("emptied-line")
def _(shop):
    shop.percent(100, "A", stackable=True)
    shop.percent(10, stackable=True)
    shop.holds(A=1, B=1)


def _wholesale(shop: Shop) -> None:
    shop.percent(20, "A")
    shop.percent(50, "B")
    shop.holds(A=1, B=1)
    cast(Any, shop.cart)._b2b_pricing = B2BPricingContext(
        group=CustomerGroupFactory(discount_percent=Decimal(5)), prices={}
    )


CASES["wholesale"] = CASES["wholesale-without"] = _wholesale


def _rows() -> dict[str, tuple[dict[str, Decimal], Decimal]]:
    page = (settings.BASE_DIR / "docs" / "promotions.md").read_text()
    table = page.partition("| Case | Promotions |")[2].partition("\n\n")[0]
    return {
        name: (
            {
                product: Decimal(amount)
                for product, amount in re.findall(r"([ABC]) ([\d.]+)", lines)
            },
            Decimal(total),
        )
        for name, lines, total in re.findall(
            r"^\| `([^`]+)` \|[^|]+\|[^|]+\| ([^|]+) \| ([\d.]+) \|$",
            table,
            re.MULTILINE,
        )
    }


ROWS = _rows()


def test_the_table_and_the_cases_are_the_same():
    assert ROWS.keys() == CASES.keys()


@pytest.mark.parametrize("name", CASES)
def test_the_case(name):
    settings_on = {
        "PROMOTIONS_ENABLED": True,
        "B2B_ALLOW_PROMOTIONS": name == "wholesale",
    }
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: settings_on.get(key, default),
    ):
        shop = Shop()
        CASES[name](shop)

        result = PromotionEngine.evaluate(shop.cart, user=shop.user)

    lines, total = ROWS[name]
    assert {
        shop.lines[pk]: amount for pk, amount in result.line_discounts.items()
    } == lines
    assert result.discount_total.amount == total == sum(lines.values())
    # One use of each promotion that took anything off, with its own part.
    assert all(
        entry.amount.amount == sum(entry.line_amounts.values()) > 0
        for entry in result.applied
    )
    assert [reason for _code, reason in result.rejected] == shop.refused
    assert (len(result.gift_items), result.free_shipping) == (
        (1, True) if name == "gift-and-shipping" else (0, False)
    )


def test_a_unit_costs_the_page_price_whatever_the_quantity():
    """10% off 0.15 is 0.02 (half up) for one, so 0.20 for ten: ten times
    0.13, not 1.35."""
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: {"PROMOTIONS_ENABLED": True}.get(
            key, default
        ),
    ):
        promotion = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC, benefit_value=Decimal(10)
        )
        product = ProductFactory(
            price=Decimal("0.15"),
            discount_percent=Decimal(0),
            vat=Vat.objects.get_or_create(value=Decimal(0))[0],
            active=True,
        )
        cart = CartFactory(is_guest=True)
        cart.items.all().delete()
        CartItemFactory(cart=cart, product=product, quantity=10)

        charged = (
            cart.total_price.amount
            - PromotionEngine.evaluate(cart).discount_total.amount
        )

        assert charged == Decimal("1.30")
        assert PromotionEngine.single_unit_discount(
            [promotion], product, product.final_price
        ) == Decimal("0.02")
