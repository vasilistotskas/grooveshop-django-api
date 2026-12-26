"""``manage.py backfill_offered_prices``: what everybody was offered before
``ProductOfferSpell`` existed, as far as the store's own rows prove it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection
from extra_settings.models import Setting

from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models import ProductOfferSpell
from product.models.product import Product
from product.pricing import offer_backfill
from product.tasks import reevaluate_price_episodes
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion
from tests.utils.staff import store_tenant
from vat.models import Vat

pytestmark = pytest.mark.django_db

OPENED = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


class Shop:
    """A product at 12.40, on sale for 60 days, in a store whose release does
    not record offers yet: ``forgets`` drops what the code under test wrote."""

    def __init__(self) -> None:
        self.now = OPENED
        self.category = ProductCategoryFactory()
        self.pk = ProductFactory(
            active=True,
            category=self.category,
            vat=Vat.objects.get_or_create(value=Decimal(24))[0],
            price=Decimal("10.00"),
            discount_percent=Decimal(0),
            stock=5,
            num_images=0,
            num_reviews=0,
        ).pk
        self.days(60)

    @property
    def product(self) -> Product:
        return Product._base_manager.get(pk=self.pk)

    def days(self, count: int) -> datetime:
        self.now += timedelta(days=count)
        return self.now

    def save(self, **changes: Any) -> None:
        product = self.product
        for name, value in changes.items():
            setattr(product, name, value)
        product.save(update_fields=list(changes))

    def code(self, **fields: Any) -> Promotion:
        """The code 20% off the whole order."""
        promotion = PromotionFactory(
            **{
                "trigger": PromotionTrigger.CODE,
                "target_scope": TargetScope.ORDER,
                "benefit_type": BenefitType.PERCENTAGE,
                "benefit_value": Decimal(20),
                **fields,
            }
        )
        PromotionCodeFactory(promotion=promotion)
        return promotion

    def forgets(self) -> None:
        ProductOfferSpell.objects.all().delete()

    def recorded(self) -> list[tuple[Decimal, datetime, datetime | None]]:
        return [
            (row.price.amount, row.valid_from, row.valid_to)
            for row in self.product.offer_spells.order_by("valid_from", "id")
        ]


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
    clock: dict[str, Shop] = {}
    with patch(
        "django.utils.timezone.now",
        side_effect=lambda: clock["shop"].now if clock else OPENED,
    ):
        # The clock starts before the shop, which moves it.
        shop = Shop.__new__(Shop)
        shop.now = OPENED
        clock["shop"] = shop
        shop.__init__()
        yield shop


def _run(*args: str) -> str:
    out = StringIO()
    with (
        patch.object(offer_backfill, "BATCH_SIZE", 1),
        # The suite's own schema is the public one.
        patch(
            "product.management.commands.backfill_offered_prices.Command"
            ".require_tenant_scope",
            False,
        ),
    ):
        call_command("backfill_offered_prices", *args, stdout=out)
    return out.getvalue()


def test_records_a_code_that_runs(shop):
    began = shop.now
    shop.code()
    shop.days(10)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), began, shop.now)]
    assert "1 periods recorded for 1 products; 0 left out" in out
    shop.save(discount_percent=Decimal(50))
    assert shop.product.prior_price == Decimal("9.92")


def test_ends_where_the_record_begins(shop):
    began = shop.now
    shop.code()
    release = shop.days(10)
    shop.forgets()
    reevaluate_price_episodes()
    shop.days(1)

    _run()

    assert shop.recorded() == [
        (Decimal("9.92"), began, release),
        (Decimal("9.92"), release, None),
    ]


def test_a_second_run_adds_nothing(shop):
    shop.code()
    shop.days(10)
    shop.forgets()
    _run()
    recorded = shop.recorded()
    shop.days(1)

    assert "0 periods recorded for 0 products" in _run()
    assert shop.recorded() == recorded


def test_a_dry_run_says_the_same_and_writes_nothing(shop):
    shop.code()
    shop.days(10)
    shop.forgets()

    out = _run("--dry-run")

    assert "1 periods to record for 1 products; 0 left out" in out
    assert shop.recorded() == []


def test_records_one_that_ended_by_its_date(shop):
    began = shop.now
    ended = began + timedelta(days=5)
    shop.code(ends_at=ended)
    shop.days(10)
    shop.forgets()

    _run()

    assert shop.recorded() == [(Decimal("9.92"), began, ended)]


def test_leaves_out_one_that_ended_more_than_30_days_ago(shop):
    shop.code(ends_at=shop.now + timedelta(days=5))
    shop.days(36)
    shop.forgets()

    assert "0 periods recorded" in _run()


def test_begins_when_the_promotion_was_last_saved(shop):
    """What it offered before that is not in its row, and is named."""
    promotion = shop.code()
    saved = shop.days(4)
    promotion.benefit_value = Decimal(10)
    promotion.save()
    shop.days(6)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("11.16"), saved, shop.now)]
    assert (
        f"promotion {promotion.pk}: {saved:%Y-%m-%d %H:%M} to "
        f"{shop.now:%Y-%m-%d %H:%M} UTC; what it offered before is not "
        "recorded"
    ) in out


def test_begins_when_its_code_was_last_saved(shop):
    promotion = shop.code()
    saved = shop.days(4)
    promotion.codes.get().save()
    shop.days(6)
    shop.forgets()

    _run()

    assert shop.recorded() == [(Decimal("9.92"), saved, shop.now)]


def test_names_one_that_is_switched_off(shop):
    promotion = shop.code()
    shop.days(4)
    promotion.is_active = False
    promotion.save()
    shop.days(2)
    shop.forgets()

    out = _run()

    assert shop.recorded() == []
    assert f"promotion {promotion.pk}: off or used up now" in out


def test_follows_the_price_and_the_time_on_sale(shop):
    began = shop.now
    shop.code()
    cut = shop.days(3)
    shop.save(price=Decimal("9.00"))
    left = shop.days(3)
    shop.save(stock=0)
    back = shop.days(2)
    shop.save(stock=5)
    shop.days(2)
    shop.forgets()

    _run()

    assert shop.recorded() == [
        (Decimal("9.92"), began, cut),
        (Decimal("8.93"), cut, left),
        (Decimal("8.93"), back, shop.now),
    ]


def test_counts_the_automatic_promotion_beside_the_code(shop):
    began = shop.now
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.ORDER,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(10),
        stackable=True,
    )
    shop.code(stackable=True)
    shop.days(10)
    shop.forgets()

    _run()

    assert shop.recorded() == [(Decimal("8.68"), began, shop.now)]


def test_leaves_out_a_page_price_the_known_promotions_do_not_give(shop):
    """An automatic percentage that ran then and is off now lowered the page's
    price: what stood beside the code is not known."""
    automatic = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.ORDER,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(10),
    )
    shop.code()
    off = shop.days(5)
    automatic.is_active = False
    automatic.save()
    shop.days(5)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), off, shop.now)]
    assert "1 left out, not proven" in out


def test_leaves_out_a_period_in_which_the_product_changed_category(shop):
    shop.code()
    shop.days(5)
    shop.save(category=ProductCategoryFactory())
    shop.days(5)
    shop.forgets()

    out = _run()

    assert shop.recorded() == []
    assert "1 left out, not proven" in out


def test_a_product_no_history_is_left_of_is_as_it_is_now(shop):
    began = shop.now
    shop.code()
    shop.days(10)
    shop.forgets()
    apps.get_model("product", "HistoricalProduct").objects.all().delete()

    _run()

    assert shop.recorded() == [(Decimal("9.92"), began, shop.now)]


def test_reads_the_products_a_promotion_names(shop):
    promotion = shop.code(target_scope=TargetScope.PRODUCTS)
    shop.days(10)
    shop.forgets()
    assert "0 periods recorded for 0 products" in _run()

    promotion.products.set([shop.pk])
    shop.forgets()

    assert "1 periods recorded for 1 products" in _run()


def test_does_not_touch_a_reduction_in_force(shop):
    shop.code()
    shop.days(10)
    shop.forgets()
    shop.save(discount_percent=Decimal(50))
    shop.forgets()
    assert shop.product.prior_price == Decimal("12.40")

    _run()
    reevaluate_price_episodes()

    assert shop.product.prior_price == Decimal("12.40")


def test_one_store_that_fails_does_not_stop_the_others():
    first, second = store_tenant("offers_first"), store_tenant("offers_second")
    seen: list[str] = []

    def run(*, dry_run: bool) -> offer_backfill.OfferBackfill:
        seen.append(connection.schema_name)
        if connection.schema_name == first.schema_name:
            raise ValueError("no such rate")
        return offer_backfill.OfferBackfill()

    with (
        patch(
            "product.management.commands.backfill_offered_prices"
            ".backfill_offers",
            side_effect=run,
        ),
        pytest.raises(CommandError, match="offers_first: ValueError"),
    ):
        call_command(
            "backfill_offered_prices", all_tenants=True, stdout=StringIO()
        )

    assert {first.schema_name, second.schema_name} <= set(seen)
