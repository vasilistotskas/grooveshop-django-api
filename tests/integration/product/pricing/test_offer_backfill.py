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
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection
from djmoney.money import Money
from extra_settings.models import Setting

from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models import ProductCategory, ProductOfferSpell
from product.models.product import Product
from product.pricing import offer_backfill, service
from product.pricing.offer_evidence import OfferEvidence
from product.tasks import reevaluate_price_episodes
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import (
    OfferPeriod,
    Promotion,
    PromotionCode,
    PromotionRedemption,
)
from tenant.models import DeferredDispatch
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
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
        self.switches_promotions()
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

    def switches_promotions(self) -> None:
        """Staff save the store's switch in the admin."""
        setting, _made = Setting.objects.get_or_create(
            name="PROMOTIONS_ENABLED",
            defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
        )
        LogEntry.objects.create(
            user=UserAccountFactory(num_addresses=0),
            content_type=ContentType.objects.get_for_model(Setting),
            object_id=str(setting.pk),
            object_repr=setting.name,
            action_flag=CHANGE,
            action_time=self.now,
        )

    def order(self, code: PromotionCode, **fields: Any) -> Order:
        """An order made now that used *code*."""
        order = OrderFactory(
            **{
                "status": OrderStatus.PENDING,
                "payment_status": PaymentStatus.PENDING,
                **fields,
            }
        )
        PromotionRedemption.objects.create(
            promotion=code.promotion,
            code=code,
            order=order,
            amount=Money(1, "EUR"),
        )
        return order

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
        OfferPeriod.objects.all().delete()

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


def test_a_run_after_a_deploy_that_stopped_goes_on_from_the_last_row(shop):
    """Nobody goes on with the record meanwhile: the release before serves."""
    began = shop.now
    promotion = shop.code()
    stopped = shop.days(10)
    shop.forgets()
    _run()
    _run()
    assert shop.recorded() == [(Decimal("9.92"), began, stopped)]
    with patch.object(service, "record_spells"):
        shop.days(1)
        promotion.is_active = False
        promotion.save()
        lower = shop.days(2)
        ended = lower + timedelta(days=3)
        shop.code(benefit_value=Decimal(60), ends_at=ended)
    shop.days(8)

    _run()

    # The day the first code went on after the deploy stopped is not proven.
    assert shop.recorded() == [
        (Decimal("9.92"), began, stopped),
        (Decimal("4.96"), lower, ended),
    ]
    shop.save(discount_percent=Decimal(50))
    assert shop.product.prior_price is None


def test_the_live_record_goes_on_from_the_price_run(shop):
    began = shop.now
    shop.code()
    hook = shop.days(10)
    shop.forgets()
    _run()
    shop.now += timedelta(minutes=15)

    reevaluate_price_episodes()

    assert shop.recorded() == [
        (Decimal("9.92"), began, hook),
        (Decimal("9.92"), shop.now, None),
    ]


def test_a_product_whose_record_is_live_is_left_alone(shop):
    shop.code()
    release = shop.days(10)
    shop.forgets()
    reevaluate_price_episodes()
    shop.days(1)

    assert "0 periods recorded for 0 products" in _run()
    assert shop.recorded() == [(Decimal("9.92"), release, None)]


class TestThePriceRun:
    """Each deploy queues it, so the one that goes live has it."""

    @pytest.fixture(autouse=True)
    def none_waits(self, shop):
        DeferredDispatch.objects.all().delete()

    def test_one_waits_for_the_last_try_of_the_deploy(self, shop):
        _run()
        shop.now += timedelta(minutes=5)

        _run()

        [row] = DeferredDispatch.objects.all()
        assert row.task_name == reevaluate_price_episodes.name
        assert (row.args, row.kwargs, row.options) == ([], {}, {})
        assert row.headers == {"_schema_name": connection.schema_name}
        assert row.schema_name == connection.schema_name
        assert row.next_attempt_at == shop.now + timedelta(minutes=15)

    def test_a_dry_run_queues_none(self, shop):
        _run("--dry-run")

        assert not DeferredDispatch.objects.exists()

    def test_a_store_with_no_products_gets_none(self, shop):
        Product._base_manager.filter(pk=shop.pk).delete()

        _run()

        assert not DeferredDispatch.objects.exists()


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
    assert (
        f"promotion {promotion.pk}: not recorded, it, or its code, was saved "
        "since"
    ) in out


@pytest.mark.parametrize(
    "terms",
    [
        {"min_quantity": 2},
        {"first_order_only": True},
        {"usage_limit_per_customer": 0},
        {"benefit_type": BenefitType.FREE_SHIPPING},
        {"starts_at": OPENED + timedelta(days=90)},
        {"ends_at": OPENED + timedelta(days=20)},
    ],
    ids=lambda terms: next(iter(terms)),
)
def test_names_one_whose_terms_or_dates_were_changed(shop, terms):
    """As it is now it offers nobody a lower price; before, it did."""
    promotion = shop.code()
    shop.days(4)
    for name, value in terms.items():
        setattr(promotion, name, value)
    promotion.save()
    shop.days(2)
    shop.forgets()

    out = _run()

    assert shop.recorded() == []
    assert (
        f"promotion {promotion.pk}: not recorded, it, or its code, was saved "
        "since: what it offered before that, if anything, left no row"
    ) in out


def test_a_code_an_automatic_one_was_left_with_does_not_date_it(shop):
    began = shop.now
    promotion = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        target_scope=TargetScope.PRODUCTS,
        benefit_type=BenefitType.FIXED_AMOUNT,
        benefit_value=Decimal(5),
        ends_at=began + timedelta(days=5),
    )
    promotion.products.set([shop.pk])
    shop.days(9)
    PromotionCodeFactory(promotion=promotion)
    shop.days(1)
    shop.forgets()

    _run()

    assert shop.recorded() == [
        (Decimal("7.40"), began, began + timedelta(days=5))
    ]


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


def test_a_product_moved_into_the_category_counts_from_then(shop):
    category = ProductCategoryFactory()
    promotion = shop.code(target_scope=TargetScope.CATEGORIES)
    promotion.categories.set([category])
    moved = shop.days(5)
    shop.save(category=category)
    shop.days(5)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), moved, shop.now)]
    assert "0 left out" in out


def test_a_product_moved_out_of_the_category_counts_until_then(shop):
    began = shop.now
    promotion = shop.code(target_scope=TargetScope.CATEGORIES)
    promotion.categories.set([shop.category])
    moved = shop.days(5)
    shop.save(category=ProductCategoryFactory())
    shop.days(5)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), began, moved)]
    assert "0 left out" in out


def test_a_product_is_what_it_was_as_the_promotion_began(shop):
    """It left the category 4 seconds later."""
    began = shop.now
    promotion = shop.code(target_scope=TargetScope.CATEGORIES)
    promotion.categories.set([shop.category])
    shop.now += timedelta(seconds=4)
    moved = shop.now
    shop.save(category=ProductCategoryFactory())
    shop.days(10)
    shop.forgets()

    _run()

    assert shop.recorded() == [(Decimal("9.92"), began, moved)]


def test_leaves_out_the_moment_between_a_spell_and_its_history_row(shop):
    """One save brought it back to sale and into another category. Its row
    comes a moment after the spell it began: neither category is proven."""
    began = shop.now
    promotion = shop.code(target_scope=TargetScope.CATEGORIES)
    promotion.categories.set([shop.category])
    left = shop.days(3)
    shop.save(stock=0)
    back = shop.days(2)
    shop.save(stock=5, category=ProductCategoryFactory())
    history = apps.get_model("product", "HistoricalProduct").objects
    assert history.filter(id=shop.pk, history_date=back).update(
        history_date=back + timedelta(seconds=1)
    )
    shop.days(5)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), began, left)]
    assert "1 left out, not proven" in out


def test_leaves_out_the_time_before_the_oldest_history_row(shop):
    shop.code()
    saved = shop.days(5)
    shop.save(category=ProductCategoryFactory())
    shop.days(5)
    shop.forgets()
    apps.get_model("product", "HistoricalProduct").objects.filter(
        history_date__lt=saved
    ).delete()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), saved, shop.now)]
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
    began = shop.now
    promotion = shop.code(target_scope=TargetScope.PRODUCTS)
    promotion.products.set([shop.pk])
    shop.days(10)
    shop.forgets()

    _run()

    assert shop.recorded() == [(Decimal("9.92"), began, shop.now)]


def test_a_product_added_to_a_promotion_later_counts_from_then(shop):
    promotion = shop.code(target_scope=TargetScope.PRODUCTS)
    added = shop.days(6)
    promotion.products.add(shop.pk)
    shop.days(4)
    shop.forgets()

    out = _run()

    assert shop.recorded() == [(Decimal("9.92"), added, shop.now)]
    assert "what it offered before is not recorded" in out


def test_a_product_added_while_it_is_read_proves_nothing(shop):
    """The change commits between the promotion's row and its lists."""
    promotion = shop.code(target_scope=TargetScope.PRODUCTS)
    shop.days(10)
    shop.forgets()
    listed = Promotion.products.through._meta.db_table
    added: list[datetime] = []

    def staff_add_it(execute, sql, params, many, context):
        if listed in sql and not added:
            shop.now += timedelta(seconds=1)
            added.append(shop.now)
            promotion.products.add(shop.pk)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(staff_add_it):
        out = _run()

    # The live record of the change, and nothing before it.
    [at] = added
    assert shop.recorded() == [(Decimal("9.92"), at, None)]
    assert f"promotion {promotion.pk}: not recorded, it, or its code" in out


def test_a_product_added_just_now_proves_nothing(shop):
    promotion = shop.code(target_scope=TargetScope.PRODUCTS)
    shop.days(10)
    promotion.products.set([shop.pk])
    shop.forgets()

    out = _run()

    assert shop.recorded() == []
    assert f"promotion {promotion.pk}: not recorded, it, or its code" in out


class TestTheSwitch:
    def test_nothing_is_written_when_nothing_says_it_was_on(self, shop):
        promotion = shop.code()
        shop.days(10)
        shop.forgets()
        LogEntry.objects.all().delete()

        out = _run()

        assert shop.recorded() == []
        assert "promotions: nothing says since when they are on" in out
        assert (
            f"promotion {promotion.pk}: not recorded, nothing says that "
            "promotions were switched on then"
        ) in out

    def test_a_promotion_counts_from_when_it_came_on(self, shop):
        shop.code()
        on = shop.days(6)
        shop.switches_promotions()
        shop.days(4)
        shop.forgets()

        out = _run()

        assert shop.recorded() == [(Decimal("9.92"), on, shop.now)]
        assert f"promotions: on since {on:%Y-%m-%d %H:%M} UTC" in out
        assert "what it offered before is not recorded" in out

    def test_while_it_is_off_the_promotions_are_named(self, shop, monkeypatch):
        promotion = shop.code()
        shop.days(10)
        shop.forgets()
        monkeypatch.setattr(PromotionEngine, "is_enabled", lambda: False)

        out = _run()

        assert shop.recorded() == []
        assert f"promotion {promotion.pk}: not recorded, nothing says" in out


class TestCodesAndUses:
    """A promotion made 40 days ago, saved once: only its code moved since."""

    @pytest.fixture
    def old(self, shop) -> PromotionCode:
        code = shop.code().codes.get()
        shop.days(35)
        return code

    def _not_recorded(self, shop, code, why: str) -> None:
        shop.days(5)
        shop.forgets()
        out = _run()
        assert shop.recorded() == []
        assert f"promotion {code.promotion_id}: not recorded, {why}" in out

    def test_a_code_switched_off_since_is_named(self, shop, old):
        old.is_active = False
        old.save()

        self._not_recorded(shop, old, "it, or its code, was saved since")

    def test_a_code_deleted_since_is_named(self, shop, old):
        old.delete()

        self._not_recorded(shop, old, "it has no code left")

    @pytest.mark.parametrize("limited", ["code", "promotion"])
    def test_one_used_up_since_is_named(self, shop, old, limited):
        self._limit(old, limited)
        shop.order(old)
        shop.order(old)

        self._not_recorded(shop, old, "its uses reached a limit, or may have")

    @pytest.mark.parametrize("limited", ["code", "promotion"])
    def test_one_whose_uses_came_back_since_is_named(self, shop, old, limited):
        """Offered again now, but not all the time."""
        self._limit(old, limited)
        shop.order(old)
        order = shop.order(old)
        Order.objects.filter(pk=order.pk).update(
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.CANCELED,
            status_updated_at=shop.now,
        )

        self._not_recorded(shop, old, "its uses reached a limit, or may have")

    @pytest.mark.parametrize("limited", ["code", "promotion"])
    def test_one_that_never_reached_its_limit_is_recorded(
        self, shop, old, limited
    ):
        self._limit(old, limited)
        shop.order(old)
        began = shop.now - timedelta(days=35)
        shop.days(5)
        shop.forgets()

        _run()

        assert shop.recorded() == [(Decimal("9.92"), began, shop.now)]

    def test_one_switched_off_for_longer_than_30_days_is_not_named(self, shop):
        promotion = shop.code()
        promotion.is_active = False
        promotion.save()
        shop.days(31)
        promotion.codes.get().save()

        assert f"promotion {promotion.pk}" not in _run()

    def _limit(self, code: PromotionCode, limited: str) -> None:
        if limited == "code":
            PromotionCode.objects.filter(pk=code.pk).update(usage_limit=2)
        else:
            Promotion.objects.filter(pk=code.promotion_id).update(
                usage_limit_total=2
            )


class TestTheCategoryTree:
    @pytest.fixture
    def parent(self, shop) -> ProductCategory:
        return ProductCategoryFactory()

    def _moves(self, shop, parent) -> datetime:
        category = ProductCategory.objects.get(pk=shop.category.pk)
        category.parent = parent
        category.save()
        return shop.now

    def test_a_category_moved_under_it_counts_from_then(self, shop, parent):
        promotion = shop.code(target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([parent])
        shop.days(6)
        moved = self._moves(shop, parent)
        shop.days(4)
        shop.forgets()

        out = _run()

        assert shop.recorded() == [(Decimal("9.92"), moved, shop.now)]
        assert "1 left out, not proven" in out

    def test_one_above_it_counts_too(self, shop, parent):
        self._moves(shop, parent)
        promotion = shop.code(target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([root := ProductCategoryFactory()])
        moved = shop.days(6)
        parent = ProductCategory.objects.get(pk=parent.pk)
        parent.parent = ProductCategory.objects.get(pk=root.pk)
        parent.save()
        shop.days(4)
        shop.forgets()

        _run()

        assert shop.recorded() == [(Decimal("9.92"), moved, shop.now)]

    def test_it_does_not_matter_to_one_that_lists_no_category(
        self, shop, parent
    ):
        began = shop.now
        shop.code()
        shop.days(6)
        self._moves(shop, parent)
        shop.days(4)
        shop.forgets()

        _run()

        assert shop.recorded() == [(Decimal("9.92"), began, shop.now)]

    def test_a_deleted_one_proves_nothing(self, shop):
        """It may have been one the promotion left out."""
        shop.code()
        shop.days(6)
        ProductCategory.objects.get(pk=shop.category.pk).delete()
        shop.days(4)
        shop.forgets()

        out = _run()

        assert shop.recorded() == []
        assert "1 left out, not proven" in out


def test_does_not_touch_a_reduction_in_force(shop):
    shop.code()
    shop.days(10)
    shop.forgets()
    # As the release before it did: it knew of no offer.
    with patch.object(PromotionEngine, "is_enabled", return_value=False):
        shop.save(discount_percent=Decimal(50))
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
        return offer_backfill.OfferBackfill(OfferEvidence(None))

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
