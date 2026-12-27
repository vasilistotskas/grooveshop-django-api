"""What a promotion offered, from one moment to another, and the prices a run
that comes late works out from it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection, transaction
from djmoney.money import Money
from extra_settings.models import Setting

from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models.category import ProductCategory
from product.models.product import Product
from product.pricing import service
from product.pricing.service import sync_product_prices
from product.tasks import reevaluate_price_episodes
from promotion import offer_sync
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import OfferPeriod, Promotion
from promotion.offer_periods import (
    forget_unread_periods,
    record_offer_periods,
    run_started_at,
)
from promotion.tasks import reindex_offer_products_task
from vat.models import Vat

OPENED = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


class Shop:
    """A product at 12.40, on sale for 60 days, in a store whose worker comes
    only when it is called (``run``)."""

    def __init__(self) -> None:
        self.now = OPENED

    def opens(self) -> None:
        self.category = ProductCategoryFactory()
        self.vat = Vat.objects.get_or_create(value=Decimal(24))[0]
        # The seeded one is as old as the test database, by the real clock.
        Vat.objects.update(updated_at=self.now)
        self.vat.refresh_from_db()
        self.pk = ProductFactory(
            active=True,
            category=self.category,
            vat=self.vat,
            price=Decimal("10.00"),
            discount_percent=Decimal(0),
            stock=5,
            num_images=0,
            num_reviews=0,
        ).pk
        self.passes(days=60)
        self.nightly()

    @property
    def product(self) -> Product:
        return Product._base_manager.get(pk=self.pk)

    def passes(self, **time: int) -> datetime:
        self.now += timedelta(**time)
        return self.now

    def save(self, **changes: Any) -> None:
        product = self.product
        for name, value in changes.items():
            setattr(product, name, value)
        product.save(update_fields=list(changes))

    def percent(self, value: int, **fields: Any) -> Promotion:
        """An automatic one off the whole order."""
        return PromotionFactory(
            **{
                "trigger": PromotionTrigger.AUTOMATIC,
                "target_scope": TargetScope.ORDER,
                "benefit_type": BenefitType.PERCENTAGE,
                "benefit_value": Decimal(value),
                **fields,
            }
        )

    def code(self, value: int, **fields: Any) -> Promotion:
        promotion = self.percent(value, trigger=PromotionTrigger.CODE, **fields)
        PromotionCodeFactory(promotion=promotion)
        return promotion

    def run(self) -> None:
        offer_sync.drain_pending()

    def nightly(self) -> None:
        reevaluate_price_episodes()

    def offered(self) -> list[tuple[str, datetime, datetime | None]]:
        return self._rows(self.product.offer_spells)

    def shown(self) -> list[tuple[str, datetime, datetime | None]]:
        return self._rows(self.product.price_spells)

    def _rows(self, spells) -> list[tuple[str, datetime, datetime | None]]:
        return [
            (str(row.price.amount), row.valid_from, row.valid_to)
            for row in spells.order_by("valid_from", "id")
        ]


@pytest.fixture
def switch(monkeypatch):
    on = {"on": True}
    original = Setting.get.__func__

    def _get(cls, key, default=None):
        if key == "PROMOTIONS_ENABLED":
            return on["on"]
        return original(cls, key, default)

    monkeypatch.setattr(Setting, "get", classmethod(_get))
    return on


@pytest.fixture
def clock(switch):
    cache.clear()
    shop = Shop()
    with (
        patch("django.utils.timezone.now", side_effect=lambda: shop.now),
        patch.object(reindex_offer_products_task, "apply_async"),
        patch("product.signals.reindex_products_by_pk", return_value=0),
    ):
        yield shop
    cache.clear()


@pytest.fixture
def shop(clock, db):
    clock.opens()
    return clock


@pytest.fixture
def all_kept():
    """The rows a run would forget as it ends, to look at."""
    with patch.object(offer_sync, "forget_unread_periods"):
        yield


def _withdraws(promotion: Promotion) -> None:
    code = promotion.codes.get()
    code.is_active = False
    code.save()


@pytest.mark.django_db(transaction=True)
class TestAnOfferThatIsOverBeforeTheRun:
    """It is recorded from when it began to when it ended. Real commits: what
    is noted of a change is what the change left."""

    @pytest.mark.parametrize(
        "ends",
        [
            _withdraws,
            lambda promotion: promotion.codes.get().delete(),
            lambda promotion: promotion.delete(),
            lambda promotion: Promotion.objects.get(
                pk=promotion.pk
            ).products.clear(),
        ],
        ids=["withdrawn", "code-deleted", "deleted", "taken-off-the-list"],
    )
    def test_a_code(self, shop, ends):
        began = shop.now
        promotion = shop.code(20, target_scope=TargetScope.PRODUCTS)
        promotion.products.set([shop.pk])
        ended = shop.passes(seconds=5)
        ends(promotion)
        shop.passes(seconds=10)

        shop.run()

        assert shop.offered() == [("9.92", began, ended)]
        shop.passes(days=5)
        shop.save(discount_percent=Decimal(50))
        assert shop.product.prior_price == Decimal("9.92")

    def test_a_code_on_the_whole_order(self, shop):
        began = shop.now
        promotion = shop.code(20)
        ended = shop.passes(seconds=5)
        promotion.delete()
        shop.passes(minutes=5)

        shop.run()

        assert shop.offered() == [("9.92", began, ended)]

    def test_a_window_between_two_sweeps(self, shop):
        began = shop.now + timedelta(minutes=1)
        ended = shop.now + timedelta(minutes=3)
        shop.code(20, starts_at=began, ends_at=ended)
        shop.run()
        shop.passes(minutes=5)

        offer_sync.refresh_window_changes()

        assert shop.offered() == [("9.92", began, ended)]

    def test_a_percentage_the_page_shows(self, shop):
        """The cart charged it, so the record of the page's price has it."""
        [(_price, opened, _until)] = shop.shown()
        began = shop.now
        promotion = shop.percent(20)
        ended = shop.passes(seconds=5)
        promotion.is_active = False
        promotion.save()
        shop.passes(seconds=10)

        shop.run()

        assert shop.shown() == [
            ("12.40", opened, began),
            ("9.92", began, ended),
            ("12.40", ended, None),
        ]
        assert shop.product.reduction_started_at is None

    def test_a_save_before_the_run_counts_it(self, shop):
        began = shop.now
        promotion = shop.code(20)
        ended = shop.passes(seconds=5)
        promotion.delete()
        shop.passes(seconds=5)

        shop.save(discount_percent=Decimal(50))

        assert shop.offered() == [("9.92", began, ended)]
        assert shop.product.prior_price == Decimal("9.92")
        shop.run()
        assert shop.offered() == [("9.92", began, ended)]


class TestTheTermsOfThatTime:
    def test_terms_edited_before_the_run(self, shop):
        began = shop.now
        promotion = shop.code(20)
        edited = shop.passes(seconds=5)
        promotion.benefit_value = Decimal(10)
        promotion.save()
        shop.passes(seconds=10)

        shop.run()

        assert shop.offered() == [
            ("9.92", began, edited),
            ("11.16", edited, None),
        ]

    def test_what_combined_with_it(self, shop):
        began = shop.now
        shop.code(20, stackable=True)
        beside = shop.passes(seconds=5)
        amount = shop.percent(
            0,
            stackable=True,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(1),
            target_scope=TargetScope.CATEGORIES,
        )
        amount.categories.set([shop.category])
        alone = shop.passes(seconds=5)
        amount.is_active = False
        amount.save()
        shop.passes(seconds=10)

        shop.run()

        assert shop.offered() == [
            ("9.92", began, beside),
            ("8.92", beside, alone),
            ("9.92", alone, None),
        ]

    def test_a_minimum_and_a_maximum(self, shop):
        began = shop.now
        promotion = shop.code(
            50,
            min_subtotal=Money(12, "EUR"),
            max_discount_amount=Money(3, "EUR"),
        )
        above = shop.passes(seconds=5)
        promotion.min_subtotal = Money(13, "EUR")
        promotion.save()
        shop.passes(seconds=10)

        shop.run()

        assert shop.offered() == [("9.40", began, above)]

    def test_a_category_that_left_the_branch(self, shop):
        began = shop.now
        parent = ProductCategoryFactory()
        shop.category.parent = parent
        shop.category.save()
        promotion = shop.code(20, target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([parent])
        left = shop.passes(seconds=5)
        shop.category.refresh_from_db()
        shop.category.parent = None
        shop.category.save()
        shop.passes(seconds=10)

        shop.run()

        assert shop.offered() == [("9.92", began, left)]


class TestWhatTheProductWasThen:
    """Its record is what was charged: nothing is worked out for a time it
    was something else."""

    def test_moved_into_the_category_after_it(self, shop):
        category = ProductCategoryFactory()
        promotion = shop.code(20, target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([category])
        shop.passes(seconds=5)
        _withdraws(promotion)
        shop.passes(seconds=5)
        shop.save(category=category)
        shop.passes(seconds=5)

        shop.run()
        shop.nightly()

        assert shop.offered() == []

    def test_the_rate_changed_after_it(self, shop):
        promotion = shop.code(20)
        shop.passes(seconds=5)
        _withdraws(promotion)
        shop.passes(seconds=5)
        with patch("product.tasks.sync_price_records.apply_async"):
            Vat.objects.filter(value=Decimal(13)).delete()
            shop.vat.value = Decimal(13)
            shop.vat.save()
        shop.passes(seconds=5)

        shop.run()

        assert shop.offered() == []

    def test_sold_out_while_it_ran(self, shop):
        shop.save(stock=0)
        shop.passes(seconds=5)
        promotion = shop.code(20)
        shop.passes(seconds=5)
        _withdraws(promotion)
        shop.passes(seconds=5)
        shop.save(stock=5)
        shop.passes(seconds=5)

        shop.run()

        assert shop.offered() == []

    def test_left_out_until_its_category_was_deleted(self, shop):
        shop.code(20)
        promotion = Promotion.objects.get()
        promotion.excluded_categories.set([shop.category])
        OfferPeriod.objects.filter(valid_to__isnull=False).delete()
        deleted = shop.passes(minutes=3)
        ProductCategory.objects.get(pk=shop.category.pk).delete()
        shop.passes(seconds=15)

        shop.run()

        [(price, began, ended)] = shop.offered()
        assert (price, ended) == ("9.92", None)
        assert began >= deleted


class TestARecordedMomentIsNotWorkedOutAgain:
    """The record of the present comes from the live promotions; what is kept
    of them can be a moment behind."""

    def _not_noted(self):
        return patch.object(offer_sync, "record_offer_periods")

    def test_recorded_between_the_commit_and_the_note(self, shop):
        began = shop.now
        with self._not_noted():
            shop.percent(10)
        sync_product_prices([shop.pk])
        shop.now += timedelta(milliseconds=5)
        record_offer_periods()
        shop.passes(seconds=15)

        shop.run()
        shop.nightly()

        assert shop.shown()[1:] == [("11.16", began, None)]
        assert shop.product.prior_price == Decimal("12.40")

    def test_an_offer_that_began_beside_one_that_was_not_noted(self, shop):
        """The run finds the percentage hours after a save recorded it. What
        is kept of the time between lacks it, and says nothing against it."""
        [(_price, opened, _until)] = shop.shown()
        begins = shop.now + timedelta(hours=1)
        shop.code(20, starts_at=begins)
        with self._not_noted():
            shop.percent(10)
        saved = shop.passes(minutes=1)
        shop.save(price=shop.product.price)
        shop.passes(hours=5)

        shop.run()

        assert shop.shown() == [
            ("12.40", opened, saved),
            ("11.16", saved, None),
        ]
        assert shop.offered() == [("9.92", begins, None)]
        product = shop.product
        assert (product.prior_price, product.reduction_started_at) == (
            Decimal("12.40"),
            saved,
        )

    def test_one_that_ended_beside_one_that_was_not_noted(self, shop):
        """The end of the code is proven. That the price of the page rose with
        it is not."""
        [(_price, opened, _until)] = shop.shown()
        begins = shop.now + timedelta(hours=1)
        ends = begins + timedelta(hours=1)
        shop.code(20, starts_at=begins, ends_at=ends)
        with self._not_noted():
            shop.percent(10)
        saved = shop.passes(minutes=1)
        shop.save(price=shop.product.price)
        shop.passes(hours=5)

        shop.run()

        assert shop.shown() == [
            ("12.40", opened, saved),
            ("11.16", saved, None),
        ]
        assert shop.offered() == [("9.92", begins, ends)]

    def test_the_same_percentage_beside_it_explains_nothing(self, shop):
        """While its window is open the periods give the price that was seen,
        and still lack the one that goes on after it."""
        [(_price, opened, _until)] = shop.shown()
        begins = shop.now + timedelta(hours=1)
        shop.percent(10, starts_at=begins, ends_at=begins + timedelta(hours=1))
        with self._not_noted():
            shop.percent(10)
        saved = shop.passes(minutes=1)
        shop.save(price=shop.product.price)
        shop.passes(hours=5)

        shop.run()

        assert shop.shown() == [
            ("12.40", opened, saved),
            ("11.16", saved, None),
        ]

    def test_a_code_that_was_not_noted_goes_on_beside_a_lesser_offer(
        self, shop
    ):
        opens = shop.now + timedelta(hours=1)
        amount = shop.percent(
            0,
            benefit_type=BenefitType.FIXED_AMOUNT,
            benefit_value=Decimal(1),
            target_scope=TargetScope.PRODUCTS,
            starts_at=opens,
        )
        amount.products.set([shop.pk])
        with self._not_noted():
            shop.code(20)
        saved = shop.passes(minutes=1)
        shop.save(price=shop.product.price)
        shop.passes(hours=5)

        shop.run()

        assert shop.offered() == [("9.92", saved, None)]

    def test_what_was_recorded_before_its_note_ends_when_it_ended(self, shop):
        """The note explains the price a moment later, so all that is kept
        from then on is believed."""
        [(_price, opened, _until)] = shop.shown()
        began = shop.now
        with self._not_noted():
            promotion = shop.percent(10)
        sync_product_prices([shop.pk])
        shop.passes(milliseconds=5)
        record_offer_periods()
        ended = shop.passes(seconds=5)
        promotion.is_active = False
        promotion.save()
        shop.passes(hours=1)

        shop.run()

        assert shop.shown() == [
            ("12.40", opened, began),
            ("11.16", began, ended),
            ("12.40", ended, None),
        ]

    def test_a_better_offer_after_a_break_no_run_saw_is_a_new_one(self, shop):
        """The page was dearer in between, so what everybody paid before the
        break is the earlier price."""
        first = shop.percent(20)
        shop.run()
        assert shop.product.prior_price == Decimal("12.40")
        shop.passes(days=5)
        first.is_active = False
        first.save()
        began = shop.passes(minutes=2)
        shop.percent(30)
        shop.passes(minutes=2)

        shop.run()

        product = shop.product
        assert (
            product.effective_price,
            product.prior_price,
            product.reduction_started_at,
        ) == (Decimal("8.68"), Decimal("9.92"), began)

    def test_a_better_window_after_a_break_no_run_saw_is_a_new_one(self, shop):
        """The same by their dates, which no change notes."""
        ends = shop.now + timedelta(days=5)
        begins = ends + timedelta(minutes=2)
        shop.percent(20, ends_at=ends)
        shop.percent(30, starts_at=begins)
        shop.run()
        shop.passes(days=5, minutes=4)

        offer_sync.refresh_window_changes()
        shop.nightly()

        product = shop.product
        assert (
            product.effective_price,
            product.prior_price,
            product.reduction_started_at,
        ) == (Decimal("8.68"), Decimal("9.92"), begins)

    def test_an_offer_that_commits_while_a_batch_reads(self, shop):
        """The batch records a new price of the product, from the moment
        before it read the promotions. So the offer is noted after what is
        recorded, and the next run finds it."""
        load = service.load_price_promotions
        Product.objects.filter(pk=shop.pk).update(price=Decimal("20.00"))
        read = shop.now

        def commits_meanwhile():
            shop.now += timedelta(milliseconds=5)
            live = load()
            code = shop.code(20)
            shop.now += timedelta(milliseconds=5)
            _withdraws(code)
            return live

        with patch.object(service, "load_price_promotions", commits_meanwhile):
            sync_product_prices([shop.pk])
        shop.passes(seconds=15)

        shop.run()

        assert shop.shown()[1:] == [("24.80", read, None)]
        assert shop.offered() == [
            (
                "19.84",
                read + timedelta(milliseconds=5),
                read + timedelta(milliseconds=10),
            )
        ]

    def test_the_rate_changed_and_then_an_offer_began(self, shop):
        with patch("product.tasks.sync_price_records.apply_async"):
            Vat.objects.filter(value=Decimal(13)).delete()
            shop.vat.value = Decimal(13)
            shop.passes(seconds=5)
            shop.vat.save()
        began = shop.passes(seconds=5)
        shop.code(20)
        shop.passes(seconds=5)

        shop.run()

        assert shop.shown()[1:] == [("11.30", began, None)]
        assert shop.offered() == [("9.04", began, None)]


class TestWhenItIsNoted:
    def test_a_category_made_under_a_covered_one(self, shop):
        promotion = shop.code(20, target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([shop.category])

        child = ProductCategoryFactory(parent=shop.category)

        current = OfferPeriod.objects.get(valid_to__isnull=True)
        assert child.pk in current.terms["categories"]

    @pytest.mark.django_db(transaction=True)
    def test_once_for_a_transaction(self, clock):
        clock.opens()
        with patch.object(offer_sync, "record_offer_periods") as note:
            with transaction.atomic():
                promotion = clock.code(20)
                promotion.excluded_products.set([clock.pk])
                promotion.save()
            assert note.call_count == 1
            with transaction.atomic():
                promotion.save()
            assert note.call_count == 2

    @pytest.mark.django_db(transaction=True)
    def test_one_deleted_that_names_no_product(self, clock, caplog):
        clock.opens()
        began = clock.now
        promotion = clock.code(20, target_scope=TargetScope.PRODUCTS)
        number = promotion.pk
        deleted = clock.passes(minutes=1)
        promotion.delete()
        clock.passes(minutes=1)

        with patch.object(offer_sync, "forget_unread_periods"):
            clock.run()

        assert list(
            OfferPeriod.objects.values_list(
                "promotion_id", "valid_from", "valid_to"
            )
        ) == [(number, began, deleted)]
        assert "was not noted" not in caplog.text

    @pytest.mark.django_db(transaction=True)
    def test_after_a_transaction_that_was_rolled_back(self, clock):
        clock.opens()
        promotion = clock.code(20)
        with patch.object(offer_sync, "record_offer_periods") as note:
            with pytest.raises(ZeroDivisionError), transaction.atomic():
                promotion.save()
                1 / 0  # noqa: B018
            assert note.call_count == 0
            promotion.save()
            assert note.call_count == 1

    def test_a_run_says_what_no_change_noted(self, shop, caplog):
        shop.passes(minutes=1)
        with patch.object(offer_sync, "record_offer_periods"):
            promotion = shop.code(20)
        assert "was not noted" not in caplog.text

        shop.run()

        assert f"promotions [{promotion.pk}] was not noted" in caplog.text

    def test_the_first_run_of_a_store_says_it_too(self, clock, db, caplog):
        with patch.object(offer_sync, "record_offer_periods"):
            promotion = clock.code(20)

        clock.run()

        assert f"promotions [{promotion.pk}] was not noted" in caplog.text

    @pytest.mark.usefixtures("all_kept")
    def test_a_window_that_is_over_is_not_one_it_missed(self, shop, caplog):
        shop.code(20, ends_at=shop.now + timedelta(minutes=1))
        shop.passes(minutes=5)

        shop.run()

        assert OfferPeriod.objects.get().valid_to == shop.now
        assert "was not noted" not in caplog.text


class TestHowLongItIsKept:
    def test_what_nothing_reads_goes_as_a_run_ends(self, shop):
        """Three ended: one after the last run that ended, two before it, of
        which one was of a promotion that goes on."""
        read, unread, offered = (shop.code(value) for value in (5, 10, 15))
        _withdraws(unread)
        shop.passes(minutes=1)
        offered.priority = 3
        offered.save()
        shop.passes(days=1)
        shop.nightly()
        shop.passes(minutes=1)
        _withdraws(read)

        forget_unread_periods()

        assert set(
            OfferPeriod.objects.values_list("promotion_id", "valid_to")
        ) == {
            (read.pk, shop.now),
            (offered.pk, None),
        }

        shop.passes(days=1)
        shop.nightly()

        assert set(
            OfferPeriod.objects.values_list("promotion_id", flat=True)
        ) == {offered.pk}

    def test_a_run_that_has_not_ended_forgets_nothing(self, clock, db):
        _withdraws(clock.code(20))
        clock.passes(days=1)

        forget_unread_periods()

        assert OfferPeriod.objects.count() == 1


class TestSinceWhen:
    """A period began after the last run that found no such offer."""

    def _began_after(self, promotion: Promotion) -> datetime | None:
        return OfferPeriod.objects.get(
            promotion_id=promotion.pk, valid_to=None
        ).began_after

    def test_a_run_compared_all_that_is_offered(self, shop):
        ran = shop.now
        shop.passes(hours=5)

        assert self._began_after(shop.code(20)) == ran

    def test_one_a_run_found_began_after_the_run_before(self, shop):
        ran = shop.now
        shop.passes(hours=5)
        with patch.object(offer_sync, "record_offer_periods"):
            promotion = shop.code(20)
        shop.passes(days=1)

        shop.nightly()

        assert self._began_after(promotion) == ran

    def test_in_a_store_no_run_has_begun_in_nothing_says(self, clock, db):
        assert self._began_after(clock.code(20)) is None

    def test_a_run_that_cannot_compare_does_not_begin(self, shop):
        ran = shop.now
        shop.passes(days=1)
        with (
            patch.object(
                offer_sync, "record_offer_periods", side_effect=ValueError
            ),
            pytest.raises(ValueError),
        ):
            offer_sync.request_catalogue_run()
        assert run_started_at() == ran

        offer_sync.start_catalogue_run()

        assert run_started_at() == shop.now


@pytest.mark.usefixtures("all_kept")
class TestWhatIsKept:
    """``OfferPeriod``: one row while the terms hold."""

    def _periods(self) -> list[tuple[int, datetime, datetime | None]]:
        return list(
            OfferPeriod.objects.order_by("valid_from", "id").values_list(
                "promotion_id", "valid_from", "valid_to"
            )
        )

    def test_a_rename_begins_no_row_and_new_terms_do(self, shop):
        began = shop.now
        promotion = shop.code(20)
        shop.passes(minutes=1)
        promotion.name = "Another name"
        promotion.save()
        assert self._periods() == [(promotion.pk, began, None)]
        edited = shop.passes(minutes=1)

        promotion.priority = 3
        promotion.save()

        assert self._periods() == [
            (promotion.pk, began, edited),
            (promotion.pk, edited, None),
        ]

    @pytest.mark.django_db(transaction=True)
    def test_a_deleted_one_keeps_its_number(self, shop):
        began = shop.now
        promotion = shop.code(20)
        number = promotion.pk
        ended = shop.passes(minutes=1)

        promotion.delete()

        assert self._periods() == [(number, began, ended)]

    def test_promotions_switched_off_end_them_all(self, shop, switch):
        began = shop.now
        promotion = shop.code(20)
        off = shop.passes(minutes=1)
        switch["on"] = False

        shop.nightly()

        assert self._periods() == [(promotion.pk, began, off)]
        assert shop.offered() == [("9.92", began, off)]

    @pytest.mark.parametrize(
        "terms",
        [{"min_quantity": 2}, {"first_order_only": True}, {"is_active": False}],
        ids=lambda terms: next(iter(terms)),
    )
    def test_one_that_offers_everybody_nothing_has_none(self, shop, terms):
        shop.code(20, **terms)

        assert self._periods() == []

    def test_one_a_change_did_not_say_is_made_up_for_by_the_run(self, shop):
        promotion = shop.code(20)
        promotion.codes.update(is_active=False)
        found = shop.passes(minutes=1)

        shop.nightly()

        assert self._periods()[0][2] == found
        record_offer_periods()
        assert len(self._periods()) == 1


class TestAChangeWhileItIsRead:
    """The terms and the lists of a promotion are several reads."""

    @pytest.mark.parametrize("change", ["edited", "deleted"])
    def test_old_terms_are_not_noted_with_new_lists(self, shop, change):
        """50% off one product becomes 10% off another. Nobody was offered
        50% off the other one."""
        other = ProductFactory(active=True, num_images=0, num_reviews=0)
        promotion = shop.percent(50, target_scope=TargetScope.PRODUCTS)
        promotion.products.set([shop.pk])
        OfferPeriod.objects.filter(valid_to__isnull=False).delete()
        listed = Promotion.products.through._meta.db_table
        changed: list[datetime] = []

        def commits_meanwhile(execute, sql, params, many, context):
            if listed in sql and not changed:
                changed.append(shop.passes(seconds=1))
                # Its own note waits for this one to end.
                with patch.object(offer_sync, "record_offer_periods"):
                    if change == "deleted":
                        Promotion.objects.get(pk=promotion.pk).delete()
                    else:
                        promotion.benefit_value = Decimal(10)
                        promotion.save()
                        promotion.products.set([other.pk])
            return execute(sql, params, many, context)

        number = promotion.pk
        with connection.execute_wrapper(commits_meanwhile):
            record_offer_periods()
        noted = shop.passes(milliseconds=5)
        record_offer_periods()

        rows = OfferPeriod.objects.filter(promotion_id=number)
        assert [
            (row.terms["benefit_value"], row.terms["products"], row.valid_to)
            for row in rows.order_by("valid_from")
        ] == [
            ("50.00", [shop.pk], noted),
            *([("10.00", [other.pk], None)] if change == "edited" else []),
        ]


def test_the_first_run_of_a_store_works_out_what_came_before_it(clock, db):
    """It kept what it offered from its first day."""
    with patch.object(Shop, "nightly"):
        clock.opens()
    began = clock.now
    promotion = clock.code(20)
    ended = clock.passes(seconds=5)
    _withdraws(promotion)
    clock.passes(hours=1)

    clock.nightly()

    assert clock.offered() == [("9.92", began, ended)]


def test_the_nightly_run_adds_nothing_to_a_complete_record(shop):
    promotion = shop.code(20)
    shop.passes(seconds=5)
    _withdraws(promotion)
    shop.passes(seconds=10)
    shop.run()
    recorded = shop.offered()

    for _night in range(2):
        shop.passes(days=1)
        shop.nightly()
        assert shop.offered() == recorded


def test_an_offer_that_lived_during_a_run_is_left_to_the_next(shop):
    """The run had passed the product when it began, and ended after it."""
    ProductFactory(active=True, num_images=0, num_reviews=0)
    slices: list[tuple[str, list[str], int]] = []
    with (
        patch.object(offer_sync, "CATALOGUE_SLICE", 1),
        patch.object(
            offer_sync,
            "_queue_slice",
            side_effect=lambda token, marks, *, after: slices.append(
                (token, marks, after)
            ),
        ),
    ):
        shop.passes(minutes=1)
        shop.nightly()
        offer_sync.record_catalogue_slice(*slices.pop())
        began = shop.passes(seconds=1)
        promotion = shop.code(20)
        ended = shop.passes(seconds=5)
        _withdraws(promotion)
        while slices:
            shop.passes(seconds=1)
            offer_sync.record_catalogue_slice(*slices.pop())
    assert shop.offered() == []
    # Whatever the change itself had asked for is lost.
    cache.clear()
    shop.passes(days=1)

    shop.nightly()

    assert shop.offered() == [("9.92", began, ended)]


def test_a_run_that_did_not_end_leaves_its_time_to_the_next(shop):
    """The products it had not reached are still to be made up for."""
    began = shop.now
    promotion = shop.code(20)
    ended = shop.passes(seconds=5)
    _withdraws(promotion)
    shop.passes(seconds=5)
    with patch.object(offer_sync, "_queue_slice"):
        shop.nightly()
    # The worker was killed: its lease has ended, its marks are still there.
    cache.delete(offer_sync._CATALOGUE_LEASE_KEY)
    shop.passes(days=1)

    shop.nightly()

    assert shop.offered() == [("9.92", began, ended)]


@pytest.mark.django_db(transaction=True)
def test_one_change_of_several_steps_is_one_offer(clock):
    """Nobody saw the promotion before its lists were filled, so the product
    it leaves out was never offered it."""
    clock.opens()
    with transaction.atomic():
        promotion = clock.code(20)
        promotion.excluded_products.set([clock.pk])

    [period] = OfferPeriod.objects.all()

    assert period.terms["excluded_products"] == [clock.pk]
    clock.passes(seconds=15)
    clock.run()
    assert clock.offered() == []


def test_an_engine_that_is_off_offers_nothing(shop):
    with patch.object(PromotionEngine, "is_enabled", return_value=False):
        shop.code(20)

    assert not OfferPeriod.objects.exists()
