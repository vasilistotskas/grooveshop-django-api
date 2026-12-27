"""``manage.py start_offer_periods``: since when each promotion that runs as
``OfferPeriod`` arrives is offered as it is, as far as the store's own rows
prove it."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from typing import Any
from unittest.mock import DEFAULT, patch

import pytest
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection
from djmoney.money import Money
from extra_settings.models import Setting

from core.db import serving_migrations
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models import ProductCategory, ProductOfferSpell
from product.models.product import Product
from product.pricing.service import LowestOffer, lowest_offer_now
from product.tasks import reevaluate_price_episodes
from promotion import first_offer_periods, offer_sync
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
from promotion.offer_periods import recorded_until
from promotion.offers import load_price_promotions
from tenant.models import DeferredDispatch
from tests.utils.staff import store_tenant
from user.factories.account import UserAccountFactory
from vat.models import Vat

pytestmark = pytest.mark.django_db

OPENED = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)

#: The migrations of a release that has the table.
KEEPS_THE_ROWS = frozenset({("promotion", "0012_offer_period")})


class Shop:
    """A product at 12.40 in a store whose promotions are on for 60 days."""

    def __init__(self) -> None:
        self.now = OPENED

    def opens(self) -> None:
        self.category = ProductCategoryFactory()
        vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        # The seeded one is as old as the test database, by the real clock.
        Vat.objects.update(updated_at=self.now)
        self.pk = ProductFactory(
            active=True,
            category=self.category,
            vat=vat,
            price=Decimal("10.00"),
            discount_percent=Decimal(0),
            stock=5,
            num_images=0,
            num_reviews=0,
        ).pk
        self.switches_promotions()
        self.passes(days=60)

    def passes(self, **time: int) -> datetime:
        self.now += timedelta(**time)
        return self.now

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

    def order(self, code: PromotionCode) -> Order:
        """An order made now that used *code*."""
        order = OrderFactory(
            status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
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

    def moves(self, category: ProductCategory, parent: ProductCategory) -> None:
        category = ProductCategory.objects.get(pk=category.pk)
        category.parent = ProductCategory.objects.get(pk=parent.pk)
        category.save()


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
        yield shop


@contextmanager
def _the_release_before_serves() -> Generator[None]:
    """It keeps no row, and its runs over every product say neither when they
    began nor when they ended."""
    with patch.multiple(
        "promotion.offer_sync",
        record_offer_periods=DEFAULT,
        note_run_started=DEFAULT,
        note_recorded_until=DEFAULT,
    ):
        yield


def _run() -> str:
    out = StringIO()
    # The suite's own schema is the public one.
    with patch(
        "promotion.management.commands.start_offer_periods.Command"
        ".require_tenant_scope",
        False,
    ):
        call_command("start_offer_periods", stdout=out)
    return out.getvalue()


def _rows() -> list[tuple[int, datetime, datetime | None]]:
    return list(
        OfferPeriod.objects.order_by("promotion_id", "valid_from").values_list(
            "promotion_id", "valid_from", "valid_to"
        )
    )


def _dated(promotion: Promotion, since: datetime) -> str:
    return (
        f"promotion {promotion.pk}: since {since:%Y-%m-%d %H:%M} UTC\n"
        "1 promotions dated, 0 not\n"
    )


def _not_dated(promotion: Promotion, why: str) -> str:
    return (
        f"promotion {promotion.pk}: since this release, not dated: {why}\n"
        "0 promotions dated, 1 not\n"
    )


SWITCH = "nothing says since when promotions are on"
USES = "its uses reached a limit once, and may have been given back since"
SAVED = "it was changed during this step"


class TestSinceWhen:
    def test_the_promotion_was_last_saved(self, shop):
        promotion = shop.code()
        saved = shop.passes(days=4)
        promotion.benefit_value = Decimal(10)
        promotion.save()
        shop.passes(days=50)

        assert _run() == _dated(promotion, saved)
        assert _rows() == [(promotion.pk, saved, None)]
        assert OfferPeriod.objects.get().terms["benefit_value"] == "10.00"

    def test_one_of_its_lists_last_changed(self, shop):
        promotion = shop.code(target_scope=TargetScope.PRODUCTS)
        added = shop.passes(days=6)
        promotion.products.add(shop.pk)
        shop.passes(days=4)

        assert _run() == _dated(promotion, added)
        assert _rows() == [(promotion.pk, added, None)]

    def test_its_code_was_last_saved(self, shop):
        promotion = shop.code()
        saved = shop.passes(days=4)
        promotion.codes.get().save()
        shop.passes(days=6)

        assert _run() == _dated(promotion, saved)

    def test_the_first_of_its_codes_was_published(self, shop):
        """Everybody could use one of them all along."""
        promotion = shop.code()
        first = shop.passes(days=2)
        promotion.codes.get().save()
        shop.passes(days=4)
        PromotionCodeFactory(promotion=promotion)
        shop.passes(days=4)

        assert _run() == _dated(promotion, first)

    def test_a_code_that_is_not_published_does_not_count(self, shop):
        promotion = shop.code()
        promotion.codes.update(is_active=False)
        published = shop.passes(days=4)
        PromotionCodeFactory(promotion=promotion)
        shop.passes(days=4)

        assert _run() == _dated(promotion, published)

    def test_a_code_an_automatic_one_was_left_with_does_not_count(self, shop):
        began = shop.now
        promotion = PromotionFactory(
            trigger=PromotionTrigger.AUTOMATIC,
            target_scope=TargetScope.ORDER,
            benefit_type=BenefitType.PERCENTAGE,
            benefit_value=Decimal(5),
        )
        shop.passes(days=9)
        PromotionCodeFactory(promotion=promotion)
        shop.passes(days=1)

        assert _run() == _dated(promotion, began)

    def test_the_switch_was_last_saved(self, shop):
        promotion = shop.code()
        on = shop.passes(days=6)
        shop.switches_promotions()
        shop.passes(days=4)

        assert _run() == _dated(promotion, on)

    def test_one_that_starts_later_has_its_terms(self, shop):
        """Its window is a part of them."""
        made = shop.now
        promotion = shop.code(starts_at=shop.now + timedelta(days=90))
        shop.passes(days=4)

        assert _run() == _dated(promotion, made)

    def test_one_that_is_over_has_no_row(self, shop):
        shop.code(ends_at=shop.now + timedelta(days=5))
        shop.passes(days=10)

        assert _run() == "0 promotions dated, 0 not\n"
        assert _rows() == []


class TestTheCategoryTree:
    @pytest.fixture
    def parent(self, shop) -> ProductCategory:
        return ProductCategoryFactory()

    def test_a_category_moved_under_it_counts_from_then(self, shop, parent):
        promotion = shop.code(target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([parent])
        moved = shop.passes(days=6)
        shop.moves(shop.category, parent)
        shop.passes(days=4)

        assert _run() == _dated(promotion, moved)

    def test_one_above_it_counts_too(self, shop, parent):
        shop.moves(shop.category, parent)
        promotion = shop.code(target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([shop.category])
        moved = shop.passes(days=6)
        shop.moves(parent, ProductCategoryFactory())
        shop.passes(days=4)

        assert _run() == _dated(promotion, moved)

    def test_one_it_does_not_cover_does_not_count(self, shop, parent):
        began = shop.now
        promotion = shop.code(target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([shop.category])
        shop.passes(days=6)
        shop.moves(parent, ProductCategoryFactory())
        shop.passes(days=4)

        assert _run() == _dated(promotion, began)

    def test_with_one_it_leaves_out_any_counts(self, shop, parent):
        """Moved out of the one left out, it is offered from then."""
        shop.moves(shop.category, parent)
        promotion = shop.code()
        promotion.excluded_categories.set([parent])
        moved = shop.passes(days=6)
        shop.moves(shop.category, ProductCategoryFactory())
        shop.passes(days=4)

        assert _run() == _dated(promotion, moved)


class TestNoDate:
    def test_when_nothing_says_that_promotions_were_on(self, shop):
        promotion = shop.code()
        shop.passes(days=10)
        LogEntry.objects.all().delete()

        assert _run() == _not_dated(promotion, SWITCH)
        assert _rows() == [(promotion.pk, shop.now, None)]

    @pytest.mark.parametrize("limited", ["code", "promotion"])
    def test_when_its_uses_reached_a_limit_and_came_back(self, shop, limited):
        code = self._limited(shop, limited)
        shop.order(code)
        Order.objects.filter(pk=shop.order(code).pk).update(
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.CANCELED,
            status_updated_at=shop.now,
        )
        shop.passes(days=5)

        assert _run() == _not_dated(code.promotion, USES)
        assert _rows() == [(code.promotion_id, shop.now, None)]

    @pytest.mark.parametrize("limited", ["code", "promotion"])
    def test_but_not_when_they_never_reached_it(self, shop, limited):
        code = self._limited(shop, limited)
        shop.order(code)
        shop.passes(days=5)

        assert _run() == _dated(code.promotion, OPENED + timedelta(days=60))

    def test_when_it_is_changed_while_the_step_runs(self, shop):
        """The change commits between its row and its dates."""
        promotion = shop.code()
        step = shop.passes(days=10)

        def record() -> set[int]:
            noted = original()
            shop.passes(seconds=1)
            Promotion.objects.filter(pk=promotion.pk).update(
                updated_at=shop.now
            )
            return noted

        original = first_offer_periods.record_offer_periods
        with patch.object(first_offer_periods, "record_offer_periods", record):
            out = _run()

        assert out == _not_dated(promotion, SAVED)
        assert _rows() == [(promotion.pk, step, None)]

    def _limited(self, shop, limited: str) -> PromotionCode:
        """Used after 35 days; its limit is as old as itself."""
        code = shop.code().codes.get()
        if limited == "code":
            PromotionCode.objects.filter(pk=code.pk).update(usage_limit=2)
        else:
            Promotion.objects.filter(pk=code.promotion_id).update(
                usage_limit_total=2
            )
        shop.passes(days=35)
        return code


def test_while_promotions_are_off_nothing_runs(shop, monkeypatch):
    shop.code()
    monkeypatch.setattr(PromotionEngine, "is_enabled", lambda: False)

    assert _run() == "0 promotions dated, 0 not\n"
    assert _rows() == []


def test_a_deploy_after_one_that_stopped_begins_the_rows_anew(shop):
    """The release before keeps none: this one went off and came back on."""
    promotion = shop.code()
    shop.passes(days=10)
    _run()
    with _the_release_before_serves():
        shop.passes(hours=1)
        promotion.is_active = False
        promotion.save()
        back = shop.passes(hours=1)
        promotion.is_active = True
        promotion.save()
    shop.passes(hours=1)

    assert _run() == _dated(promotion, back)
    assert _rows() == [(promotion.pk, back, None)]


def test_once_a_release_that_keeps_the_rows_serves_it_does_nothing(shop):
    promotion = shop.code()
    DeferredDispatch.objects.all().delete()
    noted = _rows()
    shop.passes(days=10)
    promotion.name = "Another name"
    promotion.save()
    serving_migrations.write_record(connection, KEEPS_THE_ROWS)

    out = _run()

    assert out == (
        "The release that serves keeps what promotions offered: nothing to "
        "start.\n"
    )
    assert _rows() == noted
    assert not DeferredDispatch.objects.exists()


def test_a_deploy_after_a_rollout_that_stalled_begins_the_rows_anew(shop):
    """Its hook passed, so it may serve, and its pods never came up: the
    release before noted neither that this one went off nor that it is back."""
    promotion = shop.code()
    shop.passes(days=10)
    _run()
    serving_migrations.write_unconfirmed(connection, KEEPS_THE_ROWS)
    with _the_release_before_serves():
        shop.passes(days=1)
        promotion.is_active = False
        promotion.save()
        back = shop.passes(days=5)
        promotion.is_active = True
        promotion.save()
    shop.passes(days=1)

    assert _run() == _dated(promotion, back)
    assert _rows() == [(promotion.pk, back, None)]


def test_a_run_from_before_the_rows_began_anew_replays_none_of_them(shop):
    """Their dates can be later than the truth: this one was offered all
    along, and a rename dates it after the one that is worth less."""
    began = shop.now
    promotion = shop.code()
    ProductOfferSpell.objects.all().delete()
    reevaluate_price_episodes()
    with _the_release_before_serves():
        shop.passes(days=1)
        shop.code(benefit_value=Decimal(10))
        shop.passes(days=1)
        promotion.name = "Another name"
        promotion.save()
    shop.passes(days=1)
    _run()
    shop.passes(minutes=15)

    reevaluate_price_episodes()

    assert [
        (row.price.amount, row.valid_from, row.valid_to)
        for row in ProductOfferSpell.objects.order_by("valid_from")
    ] == [(Decimal("9.92"), began, None)]


def test_a_rollback_that_was_never_confirmed_begins_the_rows_anew(shop):
    """The record still names the release that keeps them. Its hook marked the
    one that went on to serve, which keeps none."""
    promotion = shop.code()
    shop.passes(days=10)
    _run()
    serving_migrations.write_record(connection, KEEPS_THE_ROWS)
    serving_migrations.write_unconfirmed(
        connection, frozenset({("promotion", "0011_price_run")})
    )
    with _the_release_before_serves():
        shop.passes(days=1)
        promotion.is_active = False
        promotion.save()
        back = shop.passes(days=5)
        promotion.is_active = True
        promotion.save()
    shop.passes(days=1)

    assert _run() == _dated(promotion, back)
    assert _rows() == [(promotion.pk, back, None)]


def test_what_is_offered_before_the_first_run_is_worked_out(shop):
    """The rows are kept from the step on, and the run comes later."""
    _run()
    # No worker comes before the run the step has queued.
    with patch("promotion.offer_sync._mark"):
        began = shop.passes(minutes=2)
        promotion = shop.code()
        ended = shop.passes(minutes=2)
        promotion.is_active = False
        promotion.save()
    shop.passes(minutes=11)

    reevaluate_price_episodes()

    assert list(
        ProductOfferSpell.objects.values_list("valid_from", "valid_to")
    ) == [(began, ended)]


def test_the_release_before_does_not_count_as_one(shop):
    promotion = shop.code()
    began = shop.now
    shop.passes(days=10)
    serving_migrations.write_record(
        connection, frozenset({("promotion", "0011_price_run")})
    )

    assert _run() == _dated(promotion, began)


def test_a_run_under_way_as_the_rows_begin_anew_does_not_count(shop):
    """It ends after them and began before."""
    slices = []
    with patch.object(
        offer_sync,
        "_queue_slice",
        lambda token, marks, *, after: slices.append((token, marks, after)),
    ):
        offer_sync.request_catalogue_run()
    shop.passes(minutes=1)
    _run()

    [(token, marks, after)] = slices
    offer_sync.record_catalogue_slice(token, marks, after)

    assert recorded_until() == shop.now


def test_a_date_works_out_no_price_of_the_past(shop):
    """What everybody paid then is the price records' to say."""
    shop.code()
    shop.passes(days=10)
    ProductOfferSpell.objects.all().delete()
    _run()
    shop.passes(minutes=15)

    reevaluate_price_episodes()

    assert list(
        ProductOfferSpell.objects.values_list("valid_from", "valid_to")
    ) == [(shop.now, None)]


def _lowest_offer(shop: Shop) -> LowestOffer | None:
    product = Product.objects.get(pk=shop.pk)
    return lowest_offer_now(product, load_price_promotions())


def test_an_offer_that_ran_before_the_rows_has_no_earlier_price(shop):
    """Its row says since when it runs at the least. This one began ten days
    before the rename that dates it, a month after the product was 9.92."""
    product = Product.objects.get(pk=shop.pk)
    for price, days in (("8.00", 1), ("10.00", 29)):
        product.price = Decimal(price)
        product.save()
        shop.passes(days=days)
    promotion = shop.code()
    renamed = shop.passes(days=10)
    promotion.name = "Another name"
    promotion.save()
    shop.passes(days=1)
    # The releases before recorded no offer.
    ProductOfferSpell.objects.all().delete()

    assert _run() == _dated(promotion, renamed)

    assert OfferPeriod.objects.get().began_after is None
    assert _lowest_offer(shop) == LowestOffer(Decimal("9.92"), None)
    shop.passes(minutes=15)
    reevaluate_price_episodes()
    assert _lowest_offer(shop) == LowestOffer(Decimal("9.92"), None)


def test_one_whose_window_opens_after_the_step_has_it(shop):
    promotion = shop.code(starts_at=shop.now + timedelta(days=15))
    saved = shop.now
    shop.passes(days=10)

    assert _run() == _dated(promotion, saved)
    shop.passes(days=6)

    assert _lowest_offer(shop) == LowestOffer(Decimal("9.92"), Decimal("12.40"))


class TestThePriceRun:
    """Each deploy queues it, so the one that goes live has it."""

    @pytest.fixture(autouse=True)
    def none_waits(self, shop):
        DeferredDispatch.objects.all().delete()

    def test_one_waits_for_the_last_try_of_the_deploy(self, shop):
        _run()
        shop.passes(minutes=5)

        _run()

        [row] = DeferredDispatch.objects.all()
        assert row.task_name == reevaluate_price_episodes.name
        assert (row.args, row.kwargs, row.options) == ([], {}, {})
        assert row.headers == {"_schema_name": connection.schema_name}
        assert row.schema_name == connection.schema_name
        assert row.next_attempt_at == shop.now + timedelta(minutes=15)

    def test_a_store_with_no_products_gets_none(self, shop):
        Product._base_manager.filter(pk=shop.pk).delete()

        _run()

        assert not DeferredDispatch.objects.exists()


def test_one_store_that_fails_does_not_stop_the_others():
    first, second = store_tenant("offers_first"), store_tenant("offers_second")
    seen: list[str] = []

    def run() -> first_offer_periods.FirstPeriods:
        seen.append(connection.schema_name)
        if connection.schema_name == first.schema_name:
            raise ValueError("no such row")
        return first_offer_periods.FirstPeriods()

    command = "promotion.management.commands.start_offer_periods"
    with (
        patch(f"{command}.start_offer_periods", side_effect=run),
        patch(f"{command}.queue_price_run"),
        pytest.raises(
            CommandError,
            match=r"^Not started for offers_first: ValueError\('no such row'\)$",
        ),
    ):
        call_command("start_offer_periods", all_tenants=True, stdout=StringIO())

    assert {first.schema_name, second.schema_name} <= set(seen)
