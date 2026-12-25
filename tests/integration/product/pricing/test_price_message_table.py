"""The cases of the table in ``docs/product-pricing.md``: what shoppers are
told of a product's price and stock, whatever a promotion does meanwhile.

One test per row, named as the row; the names are read from the page, so
neither can gain a case the other lacks.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from extra_settings.models import Setting

from notification.enum import NotificationTypeEnum
from notification.models.notification import Notification
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models.favourite import ProductFavourite
from product.models.product import Product
from product.pricing.service import sync_product_prices
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

OFFER = "The price includes an offer that runs now and can end."


class Shop:
    """One product a shopper saved, and what happens to it."""

    def __init__(self, capture: Any, **fields: Any) -> None:
        self.capture = capture
        self.vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        self.pk = ProductFactory(
            **{
                "active": True,
                "category": ProductCategoryFactory(),
                "vat": self.vat,
                "price": Decimal("10.00"),
                "discount_percent": Decimal(0),
                "stock": 5,
                "num_images": 0,
                "num_reviews": 0,
                **fields,
            }
        ).pk
        ProductFavourite.objects.create(
            user=UserAccountFactory(num_addresses=0), product_id=self.pk
        )

    @property
    def product(self) -> Product:
        return Product.objects.get(pk=self.pk)

    def save(self, **changes: Any) -> None:
        product = self.product
        for name, value in changes.items():
            setattr(product, name, value)
        with self.capture(execute=True):
            product.save()

    def price(self, net: str) -> None:
        self.save(price=Decimal(net))

    def off(self, **changes: Any) -> None:
        """As the admin's action and the AI app do it: that column alone."""
        if changes:
            self.save(active=False, **changes)
            return
        product = self.product
        product.active = False
        with self.capture(execute=True):
            product.save(update_fields=["active"])

    def back(self) -> None:
        product = self.product
        product.active = True
        with self.capture(execute=True):
            product.save(update_fields=["active"])

    def records_catch_up(self) -> None:
        with self.capture(execute=True):
            sync_product_prices([self.pk])

    def half_off_starts(self, *, recorded: bool = True) -> None:
        PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.PRODUCTS,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(50),
            starts_at=timezone.now() - timedelta(minutes=1),
        ).products.add(self.pk)
        if recorded:
            self.records_catch_up()

    def half_off_ends(self, *, recorded: bool = True) -> None:
        Promotion.objects.update(ends_at=timezone.now())
        if recorded:
            self.records_catch_up()

    def told(self) -> list[str]:
        """The amounts named and the restocks, in order."""
        said = []
        for note in Notification.objects.order_by("pk"):
            if note.notification_type == NotificationTypeEnum.RESTOCK_FAVOURITE:
                said.append("back in stock")
                continue
            text = note.safe_translation_getter("message", language_code="en")
            [amount] = re.findall(r"(?:now|to) €([\d.]+)\. ", text)
            said.append(f"{amount} with the offer" if OFFER in text else amount)
        return said


type Steps = Callable[[Shop], None]
CASES: dict[str, tuple[Steps, list[str]]] = {}


def case(name: str, *told: str) -> Callable[[Steps], Steps]:
    def add(steps: Steps) -> Steps:
        CASES[name] = (steps, list(told))
        return steps

    return add


@case("cut", "9.92")
def _(shop):
    shop.price("8.00")


@case("rise")
def _(shop):
    shop.price("11.00")


@case("promotion-starts")
def _(shop):
    shop.half_off_starts()
    assert shop.product.effective_price == Decimal("6.20")


@case("promotion-starts-then-other-save")
def _(shop):
    shop.half_off_starts(recorded=False)
    shop.save(sku="OTHER")
    assert shop.product.effective_price == Decimal("6.20")


@case("promotion-starts-then-rise")
def _(shop):
    shop.half_off_starts(recorded=False)
    shop.price("11.00")
    assert shop.product.effective_price == Decimal("6.82")


@case("promotion-ends-then-other-save")
def _(shop):
    shop.half_off_starts()
    shop.half_off_ends(recorded=False)
    shop.save(sku="OTHER")


@case("promotion-ends-then-cut", "9.92")
def _(shop):
    shop.half_off_starts()
    shop.half_off_ends(recorded=False)
    shop.price("8.00")


@case("cut-under-promotion", "4.96 with the offer")
def _(shop):
    shop.half_off_starts()
    shop.price("8.00")


@case("back-unchanged")
def _(shop):
    shop.off()
    shop.back()


@case("back-after-cut", "9.92")
def _(shop):
    shop.off()
    shop.price("8.00")
    assert shop.told() == []
    shop.back()


@case("back-hiding-save-cuts", "9.92")
def _(shop):
    shop.off(price=Decimal("8.00"))
    assert shop.told() == []
    shop.back()


@case("back-returning-save-cuts", "9.92")
def _(shop):
    shop.off()
    shop.save(active=True, price=Decimal("8.00"))


@case("back-hiding-save-raises", "11.16")
def _(shop):
    shop.off(price=Decimal("11.00"))
    shop.price("9.00")
    shop.back()


@case("back-after-rise")
def _(shop):
    shop.off()
    shop.price("11.00")
    shop.back()


@case("back-promotion-all-along-rise")
def _(shop):
    shop.half_off_starts()
    shop.off(price=Decimal("11.00"))
    shop.back()
    assert shop.product.effective_price == Decimal("6.82")


@case("back-promotion-all-along-cut", "4.96 with the offer")
def _(shop):
    shop.half_off_starts()
    shop.off()
    shop.price("8.00")
    shop.back()


@case("back-promotion-started")
def _(shop):
    shop.off()
    shop.half_off_starts()
    shop.back()
    assert shop.product.effective_price == Decimal("6.20")


@case("back-promotion-started-and-cut", "4.96 with the offer")
def _(shop):
    shop.off()
    shop.price("8.00")
    # The return itself records the promotion.
    shop.half_off_starts(recorded=False)
    shop.back()


@case("back-promotion-ended")
def _(shop):
    shop.half_off_starts()
    shop.off()
    shop.half_off_ends()
    shop.back()


@case("back-promotion-ended-and-cut")
def _(shop):
    shop.half_off_starts()
    shop.off()
    shop.half_off_ends()
    shop.price("8.00")
    shop.back()
    assert shop.product.effective_price == Decimal("9.92")


@case("back-promotion-ended-and-deep-cut", "4.96")
def _(shop):
    shop.half_off_starts()
    shop.off()
    shop.half_off_ends()
    shop.price("4.00")
    shop.back()


@case("back-vat-rate-edited", "11.30")
def _(shop):
    shop.off()
    Vat.objects.filter(value=13).delete()
    shop.vat.value = Decimal(13)
    with shop.capture(execute=True):
        shop.vat.save()
    shop.back()


@case("back-deleted-and-restored", "9.92")
def _(shop):
    with shop.capture(execute=True):
        shop.product.delete()
    deleted = Product._base_manager.get(pk=shop.pk)
    deleted.price = Decimal("8.00")
    with shop.capture(execute=True):
        deleted.save()
    assert shop.told() == []
    with shop.capture(execute=True):
        Product._base_manager.get(pk=shop.pk).restore()


@case("back-without-history", "9.92")
def _(shop):
    Product.history.all().delete()
    shop.off()
    Product.history.all().delete()
    shop.price("8.00")
    Product.history.all().delete()
    shop.back()


@case("back-twice", "9.92")
def _(shop):
    shop.off()
    shop.price("8.00")
    shop.back()
    shop.off()
    shop.back()


@case("back-restocked", "back in stock")
def _(shop):
    shop.save(stock=0)
    shop.off()
    shop.save(stock=4)
    assert shop.told() == []
    shop.back()


@case("back-restocked-in-stock-before")
def _(shop):
    shop.off()
    shop.save(stock=0)
    shop.save(stock=4)
    shop.back()


@case("back-returning-save-restocks", "back in stock")
def _(shop):
    shop.save(stock=0)
    shop.off()
    shop.save(active=True, stock=4)


@case("back-returning-save-restocks-in-stock-before")
def _(shop):
    shop.off()
    shop.save(stock=0)
    shop.save(active=True, stock=4)


@case("never-on-sale")
def _(shop):
    shop.price("8.00")
    shop.save(stock=4)
    shop.back()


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


@pytest.mark.parametrize("name", CASES)
def test_the_case(name, django_capture_on_commit_callbacks):
    steps, told = CASES[name]
    made = (
        {"active": False, "stock": 0, "price": Decimal("10.00")}
        if name == "never-on-sale"
        else {}
    )
    shop = Shop(django_capture_on_commit_callbacks, **made)

    steps(shop)

    assert shop.told() == told
    product = Product._base_manager.get(pk=shop.pk)
    assert (
        product.off_sale_price,
        product.off_sale_own_price,
        product.off_sale_stock,
    ) == (None, None, None)


def test_the_table_and_the_cases_are_the_same():
    page = (settings.BASE_DIR / "docs" / "product-pricing.md").read_text()
    table = page.partition("| Case | What happens | Customers are told |")[
        2
    ].partition("\n\n")[0]
    rows = re.findall(r"^\| `([^`]+)` \|.*\| ([^|]+) \|$", table, re.MULTILINE)

    def said(text: str) -> list[str]:
        text = text.removesuffix(", once").replace(", with", " with")
        return [] if text == "nothing" else [text]

    assert {name: said(text) for name, text in rows} == {
        name: told for name, (_steps, told) in CASES.items()
    }
    assert len(rows) == len(CASES)
