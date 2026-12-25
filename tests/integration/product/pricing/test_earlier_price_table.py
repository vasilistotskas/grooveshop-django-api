"""The earlier-price table of ``docs/product-pricing.md``: what every surface
says a product costs, and the earlier price it may name, when a promotion
covers the whole order, or the product was off sale or sold out for a while.

One test per row, named as the row; the rows are read from the page, so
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
from django.urls import reverse
from djmoney.money import Money
from extra_settings.models import Setting
from rest_framework.test import APIClient

from notification.enum import NotificationTypeEnum
from notification.models.notification import Notification
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models.favourite import ProductFavourite
from product.models.product import Product
from product.models.translation import ProductTranslation
from product.tasks import reevaluate_price_episodes
from promotion import offer_sync
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
from promotion.tasks import reindex_offer_products_task
from search.serializers import ProductTranslationSerializer
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

OPENED = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


class Shop:
    """One product a shopper saved, on sale at 12.40, and a clock."""

    def __init__(self, *, active: bool = True) -> None:
        self.now = OPENED
        self.category = ProductCategoryFactory()
        self.active = active
        self.pk = 0

    def opens(self) -> None:
        self.pk = ProductFactory(
            active=self.active,
            category=self.category,
            vat=Vat.objects.get_or_create(value=Decimal(24))[0],
            price=Decimal("10.00"),
            discount_percent=Decimal(0),
            stock=5,
            num_images=0,
            num_reviews=0,
        ).pk
        ProductFavourite.objects.create(
            user=UserAccountFactory(num_addresses=0), product_id=self.pk
        )

    @property
    def product(self) -> Product:
        return Product._base_manager.get(pk=self.pk)

    def days(self, count: int) -> None:
        """Days pass; the nightly sweep runs at the end of them."""
        self.now += timedelta(days=count)
        reevaluate_price_episodes()

    def save(self, **changes: Any) -> None:
        product = self.product
        for name, value in changes.items():
            setattr(product, name, value)
        product.save(update_fields=list(changes))

    def off(self, **changes: Any) -> None:
        self.save(active=False, **changes)

    def back(self, **changes: Any) -> None:
        self.save(active=True, **changes)

    def sells_out(self, **changes: Any) -> None:
        self.save(stock=0, **changes)

    def restocks(self, **changes: Any) -> None:
        self.save(stock=5, **changes)

    def order_wide(self, **fields: Any) -> Promotion:
        return PromotionFactory(
            **{
                "trigger": PromotionTrigger.AUTOMATIC,
                "target_scope": TargetScope.ORDER,
                "benefit_type": BenefitType.PERCENTAGE,
                "benefit_value": Decimal(10),
                **fields,
            }
        )

    def told(self) -> str:
        """The last message about the price, or "nothing"."""
        note = (
            Notification.objects.exclude(
                notification_type=NotificationTypeEnum.RESTOCK_FAVOURITE
            )
            .order_by("pk")
            .last()
        )
        if note is None:
            return "nothing"
        text = note.safe_translation_getter("message", language_code="en")
        old = re.search(r"from €([\d.]+) to €([\d.]+)\. ", text)
        if old:
            return f"from {old[1]} to {old[2]}"
        [new] = re.findall(r"is now €([\d.]+)\. ", text)
        return f"now {new}"


type Steps = Callable[[Shop], None]
#: name -> (steps, price now, earlier price, percent, what customers are told)
CASES: dict[str, tuple[Steps, str, str, str, str]] = {}


def case(
    name: str, now: str, earlier: str, percent: str, told: str
) -> Callable[[Steps], Steps]:
    def add(steps: Steps) -> Steps:
        CASES[name] = (steps, now, earlier, percent, told)
        return steps

    return add


@case("order-wide", "11.16", "12.40", "10", "nothing")
def _(shop):
    shop.order_wide()


@case("order-wide-ended-then-markdown", "11.78", "none", "none", "now 11.78")
def _(shop):
    promotion = shop.order_wide()
    shop.days(3)
    promotion.is_active = False
    promotion.save()
    shop.days(1)
    shop.save(discount_percent=Decimal(5))


@case(
    "order-wide-long-ended-then-markdown",
    "11.78",
    "12.40",
    "5",
    "from 12.40 to 11.78",
)
def _(shop):
    promotion = shop.order_wide()
    shop.days(3)
    promotion.is_active = False
    promotion.save()
    shop.days(31)
    shop.save(discount_percent=Decimal(5))


@case("order-wide-fixed-amount", "12.40", "none", "none", "nothing")
def _(shop):
    shop.order_wide(
        benefit_type=BenefitType.FIXED_AMOUNT, benefit_value=Decimal(5)
    )


@case("order-wide-with-a-ceiling", "12.40", "none", "none", "nothing")
def _(shop):
    shop.order_wide(max_discount_amount=Money(Decimal(3), "EUR"))


@case("order-wide-with-a-condition", "12.40", "none", "none", "nothing")
def _(shop):
    shop.order_wide(min_subtotal=Decimal(1))
    shop.order_wide(min_quantity=1)
    shop.order_wide(first_order_only=True)
    shop.order_wide(usage_limit_per_customer=1)
    shop.order_wide(trigger=PromotionTrigger.CODE)


@case("order-wide-without-this-product", "12.40", "none", "none", "nothing")
def _(shop):
    shop.order_wide().excluded_categories.set([shop.category])


@case("order-wide-then-cut", "8.93", "12.40", "27", "from 12.40 to 8.93")
def _(shop):
    shop.order_wide()
    shop.save(price=Decimal("8.00"))


@case("order-wide-beside-another", "11.16", "12.40", "10", "nothing")
def _(shop):
    shop.order_wide()
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.PRODUCTS,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(50),
    ).products.set([ProductFactory(num_images=0, num_reviews=0)])


@case("off-sale-raised", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.off()
    shop.save(price=Decimal("20.00"))
    shop.days(40)
    shop.back(discount_percent=Decimal(60))


@case("off-sale-raised-briefly", "9.92", "12.40", "20", "from 12.40 to 9.92")
def _(shop):
    shop.off(price=Decimal("20.00"))
    shop.days(10)
    shop.back(discount_percent=Decimal(60))


@case(
    "off-sale-lower-price-before", "9.92", "11.16", "11", "from 11.16 to 9.92"
)
def _(shop):
    shop.save(price=Decimal("9.00"))
    shop.days(40)
    shop.save(price=Decimal("10.00"))
    shop.days(25)
    shop.off()
    shop.days(10)
    Notification.objects.all().delete()
    shop.back(discount_percent=Decimal(20))


@case("never-on-sale-before", "9.92", "none", "none", "nothing")
def _(shop):
    shop.back(discount_percent=Decimal(20))


@case("on-sale-25-days-in-all", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.back()
    shop.days(20)
    shop.off()
    shop.days(20)
    shop.back()
    shop.days(5)
    shop.save(discount_percent=Decimal(20))


@case("on-sale-30-days-in-all", "9.92", "12.40", "20", "from 12.40 to 9.92")
def _(shop):
    shop.back()
    shop.days(20)
    shop.off()
    shop.days(20)
    shop.back()
    shop.days(10)
    shop.save(discount_percent=Decimal(20))


def _reduced(shop: Shop) -> None:
    shop.save(discount_percent=Decimal(20))
    shop.days(10)
    Notification.objects.all().delete()


@case("reduced-off-and-back", "9.92", "12.40", "20", "nothing")
def _(shop):
    _reduced(shop)
    started = shop.product.reduction_started_at
    shop.off()
    shop.days(5)
    shop.back()
    assert shop.product.reduction_started_at == started


@case("reduced-off-and-back-lower", "7.44", "9.92", "25", "from 9.92 to 7.44")
def _(shop):
    _reduced(shop)
    shop.off()
    shop.days(5)
    shop.back(discount_percent=Decimal(40))


@case("reduced-off-cut-and-back", "7.44", "9.92", "25", "from 9.92 to 7.44")
def _(shop):
    _reduced(shop)
    shop.off(discount_percent=Decimal(40))
    shop.days(5)
    shop.back()


@case("reduced-off-raised-and-back", "9.92", "12.40", "20", "nothing")
def _(shop):
    _reduced(shop)
    started = shop.product.reduction_started_at
    shop.off(price=Decimal("20.00"), discount_percent=Decimal(0))
    shop.days(5)
    shop.back(price=Decimal("10.00"), discount_percent=Decimal(20))
    assert shop.product.reduction_started_at == started


@case("reduced-off-30-days", "9.92", "none", "none", "nothing")
def _(shop):
    _reduced(shop)
    shop.off()
    shop.days(30)
    shop.back()


@case("reduced-while-off-sale", "9.92", "12.40", "20", "from 12.40 to 9.92")
def _(shop):
    shop.off()
    shop.days(2)
    shop.save(discount_percent=Decimal(20))
    assert shop.product.reduction_started_at is None
    shop.days(8)
    shop.back()
    assert shop.product.reduction_started_at == shop.now


@case("deleted-raised-and-restored", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.product.delete()
    shop.save(price=Decimal("20.00"))
    shop.days(40)
    shop.save(discount_percent=Decimal(60))
    shop.product.restore()


@case("sold-out-raised", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.sells_out()
    shop.save(price=Decimal("20.00"))
    shop.days(40)
    shop.restocks(discount_percent=Decimal(60))


@case("sold-out-raised-briefly", "9.92", "12.40", "20", "from 12.40 to 9.92")
def _(shop):
    shop.sells_out(price=Decimal("20.00"))
    shop.days(10)
    shop.restocks(discount_percent=Decimal(60))


@case("in-stock-25-days-in-all", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.back()
    shop.days(20)
    shop.sells_out()
    shop.days(20)
    shop.restocks()
    shop.days(5)
    shop.save(discount_percent=Decimal(20))


@case("in-stock-30-days-in-all", "9.92", "12.40", "20", "from 12.40 to 9.92")
def _(shop):
    shop.back()
    shop.days(20)
    shop.sells_out()
    shop.days(20)
    shop.restocks()
    shop.days(10)
    shop.save(discount_percent=Decimal(20))


@case("sold-out-then-reduced", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.sells_out()
    shop.days(2)
    shop.save(discount_percent=Decimal(20))
    assert shop.product.reduction_started_at is None
    shop.days(8)


@case("sold-out-reduced-and-back", "9.92", "12.40", "20", "now 9.92")
def _(shop):
    shop.sells_out()
    shop.days(2)
    shop.save(discount_percent=Decimal(20))
    shop.days(8)
    shop.restocks()
    assert shop.product.reduction_started_at == shop.now


@case("reduced-sold-out", "9.92", "12.40", "20", "nothing")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.days(5)


@case("reduced-sold-out-and-back", "9.92", "12.40", "20", "nothing")
def _(shop):
    _reduced(shop)
    started = shop.product.reduction_started_at
    shop.sells_out()
    shop.days(5)
    shop.restocks()
    assert shop.product.reduction_started_at == started


@case("reduced-sold-out-30-days", "9.92", "none", "none", "nothing")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.days(30)


@case("reduced-sold-out-30-days-and-back", "9.92", "none", "none", "nothing")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.days(30)
    shop.restocks()


@case("reduced-sold-out-cut", "7.44", "none", "none", "now 7.44")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.days(2)
    shop.save(discount_percent=Decimal(40))
    shop.days(3)


@case("reduced-sold-out-cut-and-back", "7.44", "9.92", "25", "now 7.44")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.days(2)
    shop.save(discount_percent=Decimal(40))
    shop.days(3)
    shop.restocks()


@case("reduced-sold-out-raised", "11.16", "none", "none", "nothing")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.days(2)
    shop.save(price=Decimal("9.00"), discount_percent=Decimal(0))
    shop.days(3)


@case("reduced-sold-out-made-regular", "9.92", "none", "none", "nothing")
def _(shop):
    _reduced(shop)
    shop.sells_out()
    shop.save(price=Decimal("8.00"), discount_percent=Decimal(0))


@case(
    "reduced-sold-out-raised-and-back",
    "9.92",
    "12.40",
    "20",
    "from 12.40 to 9.92",
)
def _(shop):
    _reduced(shop)
    started = shop.product.reduction_started_at
    shop.sells_out()
    shop.save(price=Decimal("9.00"), discount_percent=Decimal(0))
    shop.days(5)
    shop.restocks(price=Decimal("10.00"), discount_percent=Decimal(20))
    assert shop.product.reduction_started_at == started


@case(
    "sold-out-lower-price-meanwhile",
    "9.92",
    "12.40",
    "20",
    "from 12.40 to 9.92",
)
def _(shop):
    shop.sells_out(price=Decimal("8.00"))
    shop.days(10)
    shop.restocks(price=Decimal("10.00"))
    shop.days(5)
    Notification.objects.all().delete()
    shop.save(discount_percent=Decimal(20))


@case("sold-out-order-wide-and-back", "11.16", "12.40", "10", "nothing")
def _(shop):
    shop.sells_out()
    shop.days(2)
    shop.order_wide()
    assert shop.product.prior_price is None
    shop.days(3)
    shop.restocks()
    assert shop.product.reduction_started_at == shop.now


@case("sold-out-then-hidden", "9.92", "none", "none", "now 9.92")
def _(shop):
    shop.sells_out()
    shop.days(20)
    shop.off(price=Decimal("20.00"))
    shop.restocks()
    shop.days(20)
    shop.back(discount_percent=Decimal(60))


#: Made off sale, and the 60 days before the case are spent there.
MADE_OFF_SALE = {
    "never-on-sale-before",
    "on-sale-25-days-in-all",
    "on-sale-30-days-in-all",
    "in-stock-25-days-in-all",
    "in-stock-30-days-in-all",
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
def shop(request):
    name = getattr(request, "param", "")
    shop = Shop(active=name not in MADE_OFF_SALE)
    with patch("django.utils.timezone.now", side_effect=lambda: shop.now):
        shop.opens()
        shop.days(60)
        yield shop


def _amount(value: Any) -> str:
    return "none" if value is None else f"{Decimal(str(value)):.2f}"


def _said_by(row: dict[str, Any], *names: str) -> tuple[str, str, str]:
    price, earlier, percent = (row[name] for name in names)
    return (
        _amount(price),
        _amount(earlier),
        "none" if percent is None else str(percent),
    )


@pytest.mark.parametrize(
    ("shop", "name"), [(name, name) for name in CASES], indirect=["shop"]
)
def test_the_case(shop, name):
    steps, now, earlier, percent, told = CASES[name]
    API = ("effectivePrice", "priorPrice", "announcedDiscountPercent")
    ROW = ("effective_price", "prior_price", "announced_discount_percent")

    steps(shop)

    wanted = (now, earlier, percent)
    page = APIClient().get(reverse("product-detail", args=[shop.pk])).json()
    [listed] = [
        row
        for row in APIClient().get(reverse("product-list")).json()["results"]
        if row["id"] == shop.pk
    ]
    translation = ProductTranslation.get_meilisearch_queryset().filter(
        master_id=shop.pk
    )[0]
    assert {
        "page": _said_by(page, *API),
        "list": _said_by(listed, *API),
        "search hit": _said_by(
            ProductTranslationSerializer(translation).data, *ROW
        ),
        "search index": _said_by(translation.meili_serialize(), *ROW),
    } == dict.fromkeys(("page", "list", "search hit", "search index"), wanted)
    # What the emails, the newsletter cards and the notifications name.
    assert _amount(shop.product.announced_prior_price) == earlier
    assert (page["reductionStartedAt"] is None) == (earlier == "none")
    assert shop.told() == told


def test_the_table_and_the_cases_are_the_same():
    page = (settings.BASE_DIR / "docs" / "product-pricing.md").read_text()
    header = "| Case | What happens | Price now |"
    table = page.partition(header)[2].partition("\n\n")[0]
    rows = re.findall(
        r"^\| `([^`]+)` \|[^|]+\| ([^|]+) \| ([^|]+) \| ([^|]+) \| ([^|]+) \|$",
        table,
        re.MULTILINE,
    )

    assert {name: tuple(said) for name, *said in rows} == {
        name: tuple(said) for name, (_steps, *said) in CASES.items()
    }
    assert len(rows) == len(CASES)


def test_a_cart_of_one_pays_the_price_shown(shop):
    shop.order_wide()
    product = shop.product

    taken_off = PromotionEngine.evaluate_single_unit(
        product, product.final_price, user=None, email="", replaceable=None
    ).discount_total.amount

    assert product.final_price.amount - taken_off == product.effective_price
    assert product.effective_price == Decimal("11.16")


def test_an_order_wide_promotion_does_not_put_products_on_offer(shop):
    shop.order_wide()

    assert shop.product.offer_kind is None


class TestEveryProductIsRepriced:
    """No product is named by a promotion on the whole order."""

    def _prices(self) -> set[Decimal | None]:
        return set(Product.objects.values_list("effective_price", flat=True))

    @pytest.fixture
    def two(self, shop):
        other = Product.objects.get(pk=shop.pk)
        other.pk = other.id = None
        other.uuid = "0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
        other.sku = other.slug = ""
        other.save()
        return shop

    @pytest.mark.parametrize(
        "end",
        [
            lambda promotion: promotion.delete(),
            lambda promotion: _set(promotion, is_active=False),
            lambda promotion: _set(
                promotion, target_scope=TargetScope.PRODUCTS
            ),
            lambda promotion: _set(promotion, min_subtotal=Decimal(50)),
        ],
        ids=["deleted", "switched-off", "moved-to-products", "conditional"],
    )
    def test_as_it_starts_and_ends(self, two, end):
        promotion = two.order_wide()
        assert self._prices() == {Decimal("11.16")}

        # The suite runs a commit hook at once, before a deletion is made:
        # hold the task it queues until after.
        with patch.object(reindex_offer_products_task, "apply_async"):
            end(promotion)
        reindex_offer_products_task()

        assert self._prices() == {Decimal("12.40")}

    def test_as_its_window_opens_and_closes(self, two):
        two.order_wide(
            starts_at=two.now + timedelta(minutes=2),
            ends_at=two.now + timedelta(minutes=8),
        )
        offer_sync.refresh_window_changes()
        assert self._prices() == {Decimal("12.40")}

        two.now += timedelta(minutes=5)
        offer_sync.refresh_window_changes()
        assert self._prices() == {Decimal("11.16")}

        two.now += timedelta(minutes=5)
        offer_sync.refresh_window_changes()
        assert self._prices() == {Decimal("12.40")}

    def test_only_the_moved_ones_are_reindexed(self, two, monkeypatch):
        """Recorded a batch at a time, and reindexed together after."""
        monkeypatch.setattr(offer_sync, "BATCH_SIZE", 1)
        ids = list(Product.objects.order_by("pk").values_list("pk", flat=True))
        with patch("product.signals.reindex_products_by_pk") as reindex:
            reindex.return_value = 0
            promotion = two.order_wide()
            moved = [call.args[0] for call in reindex.call_args_list]
            reindex.reset_mock()
            promotion.priority += 1
            promotion.save()
            again = [call.args[0] for call in reindex.call_args_list]

        assert [ids_ for ids_ in moved if ids_] == [set(ids)]
        assert [ids_ for ids_ in again if ids_] == []


def _set(promotion: Promotion, **changes: Any) -> None:
    for name, value in changes.items():
        setattr(promotion, name, value)
    promotion.save()


@pytest.mark.parametrize(
    ("gone", "here"),
    [({"active": False}, {"active": True}), ({"stock": 0}, {"stock": 5})],
)
def test_the_public_history_leaves_out_the_time_off_sale(shop, gone, here):
    shop.save(price=Decimal("20.00"), **gone)
    left = shop.now
    shop.days(10)
    shop.save(price=Decimal("8.00"), **here)

    body = (
        APIClient().get(reverse("product-price-history", args=[shop.pk])).json()
    )

    def at(moment: str | None) -> datetime | None:
        return None if moment is None else datetime.fromisoformat(moment)

    assert [
        (at(spell["validFrom"]), at(spell["validTo"]), spell["price"])
        for spell in body["spells"]
    ] == [(OPENED, left, 12.4), (shop.now, None, 9.92)]
    # The record itself keeps the price it had then.
    assert list(
        shop.product.price_spells.order_by("valid_from").values_list(
            "price", "on_sale"
        )
    ) == [
        (Decimal("12.40"), True),
        (Decimal("24.80"), False),
        (Decimal("9.92"), True),
    ]
