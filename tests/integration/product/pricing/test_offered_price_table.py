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
from product.pricing.service import (
    lower_offer,
    preview_plans,
    promotion_discount_of,
    sync_product_prices,
)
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
from promotion.offer_periods import (
    load_offer_timeline,
    record_offer_periods,
)
from promotion.offers import load_price_promotions, scope_product_ids
from promotion.tasks import reindex_offer_products_task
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
        # The seeded one is as old as the test database, by the real clock.
        Vat.objects.update(updated_at=self.now)
        self.vat.refresh_from_db()
        self.pk = 0
        self.has_promotions = True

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

    def passes(self, **time: int) -> None:
        """Time passes, and no worker comes."""
        self.now += timedelta(**time)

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
    ends_at = shop.now + timedelta(days=5)
    shop.code(20, ends_at=ends_at)
    shop.days(10)
    assert shop.product.offer_spells.get().valid_to == ends_at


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


@case("minimum-amount-of-its-price")
def _(shop):
    shop.code(20, min_subtotal=Money("12.40", "EUR"))
    shop.days(10)


@case("minimum-amount-above-its-price")
def _(shop):
    dearer = shop.makes(price=Decimal("20.00"))
    shop.code(20, min_subtotal=Money("12.41", "EUR"))
    shop.days(10)
    # 24.80 meets it by itself.
    assert dearer.offer_spells.get().price == Money("19.84", "EUR")


@case("automatic-with-a-minimum-amount")
def _(shop):
    shop.percent(10, min_subtotal=Money(1, "EUR"))
    shop.days(10)
    assert shop.product.effective_price == Decimal("12.40")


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


@case("never-for-a-customer")
def _(shop):
    shop.code(20, usage_limit_per_customer=0)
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


def _reduced_with_a_code(shop: Shop, value: int) -> Promotion:
    """A 20% markdown runs; after 5 days a code beside it, for 5 more."""
    shop.save(discount_percent=Decimal(20))
    shop.days(5)
    promotion = shop.code(value).promotion
    shop.days(5)
    return promotion


@case("already-reduced-and-ended")
def _(shop):
    _ends(_reduced_with_a_code(shop, 50))
    shop.days(2)
    # The markdown did not change, so it keeps its reference.
    assert shop.product.prior_price == Decimal("12.40")


@case("already-reduced-and-ended-higher")
def _(shop):
    _ends(_reduced_with_a_code(shop, 20))
    shop.days(2)


@case("already-reduced-and-ended-with-it")
def _(shop):
    promotion = _reduced_with_a_code(shop, 20)
    promotion.ends_at = shop.now + timedelta(minutes=2)
    promotion.save()
    # Over, but no run has recorded it when the markdown goes deeper.
    shop.now += timedelta(minutes=4)


@case("already-reduced-and-made-automatic")
def _(shop):
    promotion = _reduced_with_a_code(shop, 20)
    promotion.trigger = PromotionTrigger.AUTOMATIC
    promotion.save()
    product = shop.product
    assert (product.effective_price, product.prior_price) == (
        Decimal("7.94"),
        Decimal("12.40"),
    )
    shop.days(1)


@case("reduced-before-it-is-recorded")
def _(shop):
    shop.code(20, starts_at=shop.now + timedelta(minutes=1))
    shop.now += timedelta(minutes=5)


@case("reduced-before-it-is-recorded-below-its-minimum")
def _(shop):
    shop.code(
        20,
        starts_at=shop.now + timedelta(minutes=1),
        min_subtotal=Money(10, "EUR"),
    )
    shop.now += timedelta(minutes=5)


@case("automatic-ended-by-the-markdown")
def _(shop):
    shop.percent(
        60,
        exclude_discounted_products=True,
        starts_at=shop.now + timedelta(minutes=1),
    )
    shop.now += timedelta(minutes=5)
    assert shop.product.effective_price == Decimal("12.40")


@case("automatic-begun-before-it-is-recorded")
def _(shop):
    shop.percent(10, starts_at=shop.now + timedelta(minutes=1))
    shop.now += timedelta(minutes=5)


@case("automatic-ended-before-it-is-recorded")
def _(shop):
    shop.save(discount_percent=Decimal(20))
    shop.days(5)
    promotion = shop.percent(30)
    shop.days(5)
    promotion.ends_at = shop.now + timedelta(minutes=2)
    promotion.save()
    shop.now += timedelta(minutes=4)
    assert shop.product.effective_price == Decimal("6.94")


@case("recorded-before-it-is-noted")
def _(shop):
    with patch.object(offer_sync, "record_offer_periods"):
        shop.percent(10)
    sync_product_prices([shop.pk])
    shop.passes(milliseconds=5)
    record_offer_periods()
    shop.days(10)


@case("saved-after-a-lost-note")
def _(shop):
    with patch.object(offer_sync, "record_offer_periods"):
        shop.percent(10)
    shop.passes(minutes=1)
    shop.save(price=shop.product.price)
    shop.passes(hours=5)
    shop.days(10)


@case("begun-beside-a-lost-note")
def _(shop):
    shop.code(20, starts_at=shop.now + timedelta(hours=1))
    with patch.object(offer_sync, "record_offer_periods"):
        shop.percent(10)
    shop.passes(minutes=1)
    shop.save(price=shop.product.price)
    shop.passes(hours=5)
    shop.days(10)


@case("repriced-after-promotions-went-off")
def _(shop):
    shop.percent(10, stackable=True)
    shop.code(20, stackable=True)
    shop.days(5)
    # The switch's own note is lost, and its run comes 10 minutes later.
    shop.has_promotions = False
    shop.passes(minutes=1)
    shop.save(price=Decimal("5.00"))
    shop.passes(minutes=10)
    shop.days(0)
    shop.days(3)


@case("left-out-before-its-category-was-deleted")
def _(shop):
    with patch.object(offer_sync, "_mark"):
        code = shop.code(20, without=shop.category)
        shop.passes(minutes=1)
        code.delete()
        shop.passes(minutes=2)
        ProductCategory.objects.get(pk=shop.category.pk).delete()
    shop.days(1)


@case("category-moved-under-it")
def _(shop):
    other = ProductCategoryFactory()
    shop.parent = other
    shop.code(20, "parent")
    shop.days(3)
    assert not ProductOfferSpell.objects.exists()
    _moves(shop, other)
    assert shop.product.offer_spells.get().valid_from == shop.now
    shop.days(7)


@case("category-moved-away")
def _(shop):
    shop.amount(5, "parent")
    shop.days(10)
    _moves(shop, None)
    assert shop.product.offer_spells.get().valid_to == shop.now
    shop.days(31)


@case("category-deleted")
def _(shop):
    shop.code(20, "category")
    shop.days(10)
    # The suite runs a commit hook at once, before the delete is made.
    with patch.object(reindex_offer_products_task, "apply_async"):
        ProductCategory.objects.get(pk=shop.category.pk).delete()
    reindex_offer_products_task()
    assert shop.product.offer_spells.get().valid_to == shop.now
    shop.days(31)


def _moves(shop: Shop, parent: ProductCategory | None) -> None:
    category = ProductCategory.objects.get(pk=shop.category.pk)
    category.parent = parent
    category.save()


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


@pytest.fixture
def shop(monkeypatch):
    shop = Shop()
    original = Setting.get.__func__

    def _get(cls, key, default=None):
        if key == "PROMOTIONS_ENABLED":
            return shop.has_promotions
        return original(cls, key, default)

    monkeypatch.setattr(Setting, "get", classmethod(_get))
    cache.clear()
    with patch("django.utils.timezone.now", side_effect=lambda: shop.now):
        shop.opens()
        shop.days(60)
        yield shop
    cache.clear()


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
    before = shop.product
    before.discount_percent = Decimal(50)
    [preview] = preview_plans([before])

    shop.save(discount_percent=Decimal(50))

    product = shop.product
    # What the preview of a catalogue file says of the save is what it does.
    assert (
        preview.effective_price,
        preview.prior_price,
        preview.reduction_started_at,
    ) == (
        product.effective_price,
        product.prior_price,
        product.reduction_started_at,
    )
    # All but what is offered beside the new price.
    lowest = min(
        product.offer_spells.exclude(
            valid_from__gte=shop.now, valid_to=None
        ).values_list("price", flat=True),
        default=None,
    )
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
            offer_sync.request_catalogue_run()

        assert shop.product.offer_spells.get().price == Money("9.92", "EUR")
        assert (purged.called, reindexed.called) == (False, False)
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


def test_one_the_save_ends_is_recorded_until_that_moment(shop):
    """Published minutes before, and recorded by no run yet."""
    began = shop.now + timedelta(minutes=1)
    shop.code(20, starts_at=began)
    shop.now += timedelta(minutes=5)

    shop.save(discount_percent=Decimal(50))

    assert [
        (row.price.amount, row.valid_from, row.valid_to)
        for row in shop.product.offer_spells.order_by("id")
    ] == [
        (Decimal("9.92"), began, shop.now),
        (Decimal("4.96"), shop.now, None),
    ]


def test_an_automatic_one_a_save_finds_starts_the_reduction_itself(shop):
    """No run had recorded it, and the save changes no price: the page takes
    the promotion's price over, from the earlier one."""
    began = shop.now + timedelta(minutes=1)
    shop.percent(10, starts_at=began)
    shop.now += timedelta(minutes=5)

    shop.save(price=Decimal("10.00"))

    product = shop.product
    assert (
        product.effective_price,
        product.prior_price,
        product.reduction_started_at,
    ) == (Decimal("11.16"), Decimal("12.40"), began)
    assert list(
        product.price_spells.order_by("id").values_list(
            "price", "valid_from", "valid_to"
        )
    )[-1] == (Decimal("11.16"), began, None)


def test_a_save_that_changes_no_price_records_it_from_its_start(shop):
    began = shop.now + timedelta(minutes=1)
    shop.code(20, starts_at=began)
    shop.now += timedelta(minutes=5)

    shop.save(price=Decimal("10.00"))

    [row] = shop.product.offer_spells.all()
    assert (row.price.amount, row.valid_from, row.valid_to) == (
        Decimal("9.92"),
        began,
        None,
    )


def test_a_moved_category_moves_the_page_s_own_price_at_once(shop):
    other = ProductCategoryFactory()
    shop.parent = other
    shop.percent(10, "parent")
    assert shop.product.effective_price == Decimal("12.40")

    _moves(shop, other)

    assert shop.product.effective_price == Decimal("11.16")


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


@pytest.mark.parametrize("name", CASES)
def test_what_is_kept_of_the_offers_gives_the_same_prices(shop, name):
    """``OfferPeriod`` holds all the engine reads of a promotion: the prices
    worked out from it are the ones the live promotions give."""
    CASES[name](shop)
    record_offer_periods()

    product = shop.product
    kept = load_offer_timeline().at(shop.now)
    live = load_price_promotions()

    shown = promotion_discount_of(product, live.shown)
    page = product.final_price.amount - shown
    assert promotion_discount_of(product, kept.shown) == shown
    assert lower_offer(product, kept, page) == lower_offer(product, live, page)
