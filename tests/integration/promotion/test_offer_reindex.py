"""Keeping the index's ``on_offer`` flag fresh.

Nothing here talks to Meilisearch: the reindex entry point
(``product.signals.reindex_products_by_pk``) is patched and the tests
assert WHICH products it is handed and HOW OFTEN it is reached.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from celery.schedules import crontab
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

from core.models import SweepCursor
from core.sweeps import advance_sweep
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from product.factories import ProductFactory
from product.factories.category import ProductCategoryFactory
from product.models import ProductCategory
from promotion import offer_sync
from promotion.enum import PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion, PromotionCode, PromotionRedemption
from promotion.signals import reindex_offer_on_order_canceled
from promotion.tasks import (
    reindex_offer_products_task,
    reindex_offer_window_changes_task,
)


@pytest.fixture(autouse=True)
def clean_cache(db):
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def reindexed():
    with patch(
        "product.signals.reindex_products_by_pk", return_value=0
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def scheduled():
    with patch.object(
        reindex_offer_products_task, "apply_async"
    ) as apply_async:
        yield apply_async


def _ids(mock) -> set[int]:
    """The union of product ids the patched reindex was called with."""
    return {pk for call in mock.call_args_list for pk in call.args[0]}


def _promotion(**kwargs):
    kwargs.setdefault("trigger", PromotionTrigger.AUTOMATIC)
    kwargs.setdefault("target_scope", TargetScope.PRODUCTS)
    kwargs.setdefault("is_active", True)
    return PromotionFactory(**kwargs)


@pytest.fixture
def promotions_on(monkeypatch):
    original = Setting.get.__func__

    def _get(cls, key, default=None):
        if key == "PROMOTIONS_ENABLED":
            return True
        return original(cls, key, default)

    monkeypatch.setattr(Setting, "get", classmethod(_get))


@pytest.mark.django_db
class TestCoalescing:
    def test_a_dozen_marks_schedule_one_task(
        self, django_capture_on_commit_callbacks, scheduled
    ):
        product = ProductFactory(active=True)
        category = ProductCategoryFactory()
        with django_capture_on_commit_callbacks(execute=True):
            promotion = _promotion()
            promotion.products.set([product])
            promotion.categories.set([category])
            promotion.excluded_products.set([product])
            promotion.is_active = False
            promotion.save()

        assert scheduled.call_count == 1
        assert scheduled.call_args.kwargs["countdown"] == (
            offer_sync.REINDEX_DELAY_SECONDS
        )

    def test_a_later_edit_after_the_task_ran_schedules_again(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        with django_capture_on_commit_callbacks(execute=True):
            _promotion()
        reindex_offer_products_task()
        with django_capture_on_commit_callbacks(execute=True):
            _promotion()

        assert scheduled.call_count == 2

    def test_an_offline_engine_still_queues_the_price_refresh(
        self, django_capture_on_commit_callbacks, scheduled
    ):
        """The records of what a product costs do not depend on the index
        being reachable: ``MEILISEARCH["OFFLINE"]`` is on for the whole
        suite and the task is still scheduled."""
        assert settings.MEILISEARCH["OFFLINE"] is True

        with django_capture_on_commit_callbacks(execute=True):
            promotion = _promotion()
            promotion.products.set([ProductFactory(active=True)])

        assert scheduled.call_count == 1


@pytest.mark.django_db
class TestSignals:
    def _run(self, django_capture_on_commit_callbacks, reindexed, action):
        with django_capture_on_commit_callbacks(execute=True):
            action()
        reindex_offer_products_task()
        return _ids(reindexed)

    def test_saving_a_promotion_reindexes_its_products(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        product = ProductFactory(active=True)
        promotion = _promotion()
        promotion.products.set([product])
        other = ProductFactory(active=True)
        cache.clear()

        def edit():
            promotion.is_active = False
            promotion.save()

        assert self._run(
            django_capture_on_commit_callbacks, reindexed, edit
        ) == {product.id}
        assert other.id not in _ids(reindexed)

    def test_category_scope_reindexes_the_whole_subtree(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        root = ProductCategoryFactory()
        child = ProductCategoryFactory(parent=root)
        in_child = ProductFactory(category=child, active=True)
        outside = ProductFactory(category=ProductCategoryFactory(), active=True)
        promotion = _promotion(target_scope=TargetScope.CATEGORIES)

        ids = self._run(
            django_capture_on_commit_callbacks,
            reindexed,
            lambda: promotion.categories.set([root]),
        )

        assert in_child.id in ids
        assert outside.id not in ids

    def test_removing_a_product_reindexes_it(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        """The removed product is no longer in the scope afterwards, so
        it has to be captured BEFORE the change."""
        kept = ProductFactory(active=True)
        removed = ProductFactory(active=True)
        promotion = _promotion()
        promotion.products.set([kept, removed])
        cache.clear()

        ids = self._run(
            django_capture_on_commit_callbacks,
            reindexed,
            lambda: promotion.products.remove(removed),
        )

        assert removed.id in ids

    def test_clearing_reindexes_every_former_member(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        members = ProductFactory.create_batch(2, active=True)
        promotion = _promotion()
        promotion.products.set(members)
        cache.clear()

        ids = self._run(
            django_capture_on_commit_callbacks,
            reindexed,
            promotion.products.clear,
        )

        assert ids >= {product.id for product in members}

    def test_deleting_a_promotion_reindexes_its_products(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        product = ProductFactory(active=True)
        promotion = _promotion()
        promotion.products.set([product])
        cache.clear()

        ids = self._run(
            django_capture_on_commit_callbacks, reindexed, promotion.delete
        )

        assert ids == {product.id}

    def test_exclusion_changes_reindex_the_scope(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        product = ProductFactory(active=True)
        promotion = _promotion()
        promotion.products.set([product])
        cache.clear()

        ids = self._run(
            django_capture_on_commit_callbacks,
            reindexed,
            lambda: promotion.excluded_products.add(product),
        )

        assert ids == {product.id}

    def test_the_redemption_that_reaches_the_limit_reindexes(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        product = ProductFactory(active=True)
        promotion = _promotion(usage_limit_total=1)
        promotion.products.set([product])
        cache.clear()

        ids = self._run(
            django_capture_on_commit_callbacks,
            reindexed,
            lambda: PromotionRedemption.objects.create(
                promotion=promotion, amount=Money(Decimal(1), "EUR")
            ),
        )

        assert ids == {product.id}

    def test_a_redemption_below_the_limit_does_not(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        promotion = _promotion(usage_limit_total=5)
        promotion.products.set([ProductFactory(active=True)])
        cache.clear()
        scheduled.reset_mock()

        with django_capture_on_commit_callbacks(execute=True):
            PromotionRedemption.objects.create(
                promotion=promotion, amount=Money(Decimal(1), "EUR")
            )

        assert scheduled.call_count == 0

    def test_a_redemption_on_an_unlimited_promotion_does_not(
        self, django_capture_on_commit_callbacks, scheduled, reindexed
    ):
        promotion = _promotion(usage_limit_total=None)
        cache.clear()
        scheduled.reset_mock()

        with django_capture_on_commit_callbacks(execute=True):
            PromotionRedemption.objects.create(
                promotion=promotion, amount=Money(Decimal(1), "EUR")
            )

        assert scheduled.call_count == 0


@pytest.mark.django_db
class TestUsesGivenBack:
    """Several at once: no receiver sees the count just below the limit."""

    @pytest.fixture
    def spent(self, scheduled):
        """A promotion at its limit of two, and the orders that used it."""
        promotion = _promotion(usage_limit_total=2)
        promotion.products.set([ProductFactory(active=True)])
        orders = [
            OrderFactory(
                status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
            )
            for _ in range(2)
        ]
        for order in orders:
            PromotionRedemption.objects.create(
                promotion=promotion, order=order, amount=Money(1, "EUR")
            )
        cache.clear()
        scheduled.reset_mock()
        return promotion, orders

    @staticmethod
    def _canceled(orders, payment_status):
        """Every cancel has committed before the first receiver runs."""
        Order.objects.filter(pk__in=[order.pk for order in orders]).update(
            status=OrderStatus.CANCELED,
            payment_status=payment_status,
            status_updated_at=timezone.now(),
        )
        for order in orders:
            order.refresh_from_db()
            reindex_offer_on_order_canceled(sender=Order, order=order)

    def test_two_unpaid_orders_canceled_together_reindex(
        self, django_capture_on_commit_callbacks, scheduled, reindexed, spent
    ):
        promotion, orders = spent

        with django_capture_on_commit_callbacks(execute=True):
            self._canceled(orders, PaymentStatus.CANCELED)
        reindex_offer_products_task()

        assert _ids(reindexed) == set(
            promotion.products.values_list("pk", flat=True)
        )

    def test_two_redemptions_deleted_together_reindex(
        self, django_capture_on_commit_callbacks, scheduled, reindexed, spent
    ):
        promotion, _orders = spent

        with django_capture_on_commit_callbacks(execute=True):
            PromotionRedemption.objects.filter(promotion=promotion).delete()
        reindex_offer_products_task()

        assert _ids(reindexed) == set(
            promotion.products.values_list("pk", flat=True)
        )

    def test_a_paid_order_canceled_gives_no_use_back(
        self, django_capture_on_commit_callbacks, scheduled, spent
    ):
        _, orders = spent
        PromotionRedemption.objects.filter(order=orders[0]).update(order=None)
        Promotion.objects.update(usage_limit_total=3)

        with django_capture_on_commit_callbacks(execute=True):
            self._canceled(orders[1:], PaymentStatus.COMPLETED)

        assert scheduled.call_count == 0


@pytest.mark.django_db
class TestACanceledOrderPurges:
    """An unpaid order canceled is ordinary traffic. It purges the pages that
    show the offer only where the limit had been reached."""

    @pytest.fixture
    def announced(self):
        seen: list[int] = []

        def receiver(sender, promotion_ids, **kwargs):
            seen.extend(promotion_ids)

        offer_sync.listing_changed.connect(receiver)
        yield seen
        offer_sync.listing_changed.disconnect(receiver)

    @staticmethod
    def _used(promotion, times: int, *, minutes_ago: int = 0) -> list[Order]:
        orders = [
            OrderFactory(
                status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
            )
            for _ in range(times)
        ]
        for order in orders:
            row = PromotionRedemption.objects.create(
                promotion=promotion, order=order, amount=Money(1, "EUR")
            )
            PromotionRedemption.objects.filter(pk=row.pk).update(
                created_at=timezone.now() - timedelta(minutes=minutes_ago)
            )
        return orders

    @staticmethod
    def _cancel(orders, *, minutes_ago: int = 0) -> None:
        """Every cancel has committed before the first receiver runs."""
        Order.objects.filter(pk__in=[order.pk for order in orders]).update(
            status=OrderStatus.CANCELED,
            payment_status=PaymentStatus.CANCELED,
            status_updated_at=timezone.now() - timedelta(minutes=minutes_ago),
        )
        for order in orders:
            order.refresh_from_db()
            reindex_offer_on_order_canceled(sender=Order, order=order)

    def test_not_far_below_the_limit(self, scheduled, announced):
        promotion = _promotion(usage_limit_total=1000)

        self._cancel(self._used(promotion, 3))

        assert announced == []

    def test_not_for_all_the_orders_canceled_before(self, scheduled, announced):
        """More orders than the limit used it in the end, never at once."""
        promotion = _promotion(usage_limit_total=5)
        for hours_ago in (4, 3, 2):
            minutes = hours_ago * 60
            self._cancel(
                self._used(promotion, 2, minutes_ago=minutes),
                minutes_ago=minutes - 1,
            )

        self._cancel(self._used(promotion, 1))

        assert PromotionRedemption.objects.count() == 7
        assert announced == []

    def test_the_one_that_frees_a_reached_limit(self, scheduled, announced):
        promotion = _promotion(usage_limit_total=3)
        orders = self._used(promotion, 3, minutes_ago=600)
        announced.clear()

        self._cancel(orders[:1])

        assert announced == [promotion.pk]

    def test_several_canceled_at_once(self, scheduled, announced):
        """No receiver sees the count just below the limit."""
        promotion = _promotion(usage_limit_total=4)
        orders = self._used(promotion, 4, minutes_ago=600)
        announced.clear()

        self._cancel(orders[:3])

        assert set(announced) == {promotion.pk}

    @pytest.mark.parametrize("late", [0, 90, 3600])
    def test_a_use_made_before_the_receivers_ran_hides_nothing(
        self, scheduled, announced, late
    ):
        """However late they run: a task may wait for the broker."""
        promotion = _promotion(usage_limit_total=4)
        orders = self._used(promotion, 4, minutes_ago=600)
        for number, order in enumerate(orders[:3]):
            Order.objects.filter(pk=order.pk).update(
                status=OrderStatus.CANCELED,
                payment_status=PaymentStatus.CANCELED,
                status_updated_at=timezone.now()
                - timedelta(seconds=late + 3 - number),
            )
        self._used(promotion, 1)
        announced.clear()

        for order in reversed(orders[:3]):
            order.refresh_from_db()
            reindex_offer_on_order_canceled(sender=Order, order=order)

        assert set(announced) == {promotion.pk}

    def test_just_below_the_limit_an_earlier_cancel_does_not_count(
        self, scheduled, announced
    ):
        """Three uses at the most, of a limit of four, one of them given back
        a second before the next was made."""
        promotion = _promotion(usage_limit_total=4)
        first = self._used(promotion, 3, minutes_ago=600)
        self._cancel(first[:1])
        Order.objects.filter(pk=first[0].pk).update(
            status_updated_at=timezone.now() - timedelta(seconds=1)
        )
        newest = self._used(promotion, 1)

        self._cancel(newest)

        assert announced == []

    def test_the_index_is_refreshed_as_before(self, scheduled, announced):
        promotion = _promotion(usage_limit_total=1000)
        orders = self._used(promotion, 1)
        cache.clear()
        scheduled.reset_mock()

        self._cancel(orders)

        assert scheduled.call_count == 1


@pytest.mark.django_db
class TestCodeUsageLimitPurge:
    """A public code reaching or freeing its own usage limit purges the
    offer listing, and records what its products are offered at again."""

    @pytest.fixture
    def announced(self):
        seen: list[int] = []

        def receiver(sender, promotion_ids, **kwargs):
            seen.extend(promotion_ids)

        offer_sync.listing_changed.connect(receiver)
        yield seen
        offer_sync.listing_changed.disconnect(receiver)

    @staticmethod
    def _used(
        promotion, code, times: int, *, minutes_ago: int = 0
    ) -> list[Order]:
        orders = [
            OrderFactory(
                status=OrderStatus.PENDING, payment_status=PaymentStatus.PENDING
            )
            for _ in range(times)
        ]
        for order in orders:
            row = PromotionRedemption.objects.create(
                promotion=promotion,
                code=code,
                order=order,
                amount=Money(1, "EUR"),
            )
            PromotionRedemption.objects.filter(pk=row.pk).update(
                created_at=timezone.now() - timedelta(minutes=minutes_ago)
            )
        return orders

    @staticmethod
    def _cancel(orders, *, payment_status=PaymentStatus.CANCELED) -> None:
        Order.objects.filter(pk__in=[order.pk for order in orders]).update(
            status=OrderStatus.CANCELED,
            payment_status=payment_status,
            status_updated_at=timezone.now(),
        )
        for order in orders:
            order.refresh_from_db()
            reindex_offer_on_order_canceled(sender=Order, order=order)

    def test_redemption_reaching_code_limit_purges_and_records_prices(
        self, scheduled, announced
    ):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE, usage_limit_total=None
        )
        code = PromotionCodeFactory(
            promotion=promotion, code="CAP2", usage_limit=2
        )
        cache.clear()
        scheduled.reset_mock()

        PromotionRedemption.objects.create(
            promotion=promotion, code=code, amount=Money(1, "EUR")
        )
        assert announced == []
        assert scheduled.call_count == 0

        PromotionRedemption.objects.create(
            promotion=promotion, code=code, amount=Money(1, "EUR")
        )
        assert announced == [promotion.pk]
        assert scheduled.call_count == 1

    def test_single_use_and_personal_codes_do_not_purge(
        self, scheduled, announced
    ):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE, usage_limit_total=None
        )
        single = PromotionCodeFactory(
            promotion=promotion, code="BULK1", usage_limit=1
        )
        personal = PromotionCodeFactory(
            promotion=promotion,
            code="VIP2",
            usage_limit=2,
            assigned_to_email="vip@example.test",
        )

        PromotionRedemption.objects.create(
            promotion=promotion, code=single, amount=Money(1, "EUR")
        )
        for _ in range(2):
            PromotionRedemption.objects.create(
                promotion=promotion, code=personal, amount=Money(1, "EUR")
            )

        assert announced == []

    def test_deleting_redemption_that_frees_code_limit_purges(
        self, scheduled, announced
    ):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE, usage_limit_total=None
        )
        code = PromotionCodeFactory(
            promotion=promotion, code="DEL2", usage_limit=2
        )
        rows = [
            PromotionRedemption.objects.create(
                promotion=promotion, code=code, amount=Money(1, "EUR")
            )
            for _ in range(2)
        ]
        announced.clear()
        cache.clear()
        scheduled.reset_mock()

        rows[0].delete()

        assert announced == [promotion.pk]
        assert scheduled.call_count == 1

    def test_canceled_unpaid_order_purges_only_when_code_limit_was_reached(
        self, scheduled, announced
    ):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE, usage_limit_total=None
        )
        below = PromotionCodeFactory(
            promotion=promotion, code="BELOW10", usage_limit=10
        )
        self._cancel(self._used(promotion, below, 2))
        assert announced == []

        capped = PromotionCodeFactory(
            promotion=promotion, code="CAPPED3", usage_limit=3
        )
        PromotionCode.objects.filter(pk=below.pk).update(is_active=False)
        orders = self._used(promotion, capped, 3, minutes_ago=600)
        announced.clear()
        cache.clear()
        scheduled.reset_mock()

        self._cancel(orders[:1])
        assert announced == [promotion.pk]
        assert scheduled.call_count == 1

    def test_canceled_paid_order_does_not_purge_code_limit(
        self, scheduled, announced
    ):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE, usage_limit_total=None
        )
        code = PromotionCodeFactory(
            promotion=promotion, code="PAID2", usage_limit=2
        )
        orders = self._used(promotion, code, 2, minutes_ago=600)
        announced.clear()

        self._cancel(orders[:1], payment_status=PaymentStatus.COMPLETED)

        assert announced == []


@pytest.mark.django_db
class TestListsOfAPromotion:
    """A list is part of what a promotion offers: ``updated_at`` dates both,
    from whichever side the list is changed."""

    @pytest.fixture
    def old(self) -> Promotion:
        promotion = _promotion()
        promotion.products.set([ProductFactory(active=True)])
        self._age(promotion)
        return promotion

    def _age(self, promotion: Promotion) -> None:
        Promotion.objects.filter(pk=promotion.pk).update(
            updated_at=timezone.now() - timedelta(days=40)
        )
        offer_sync.settle_marks(offer_sync.claim_pending())

    @pytest.mark.parametrize(
        "change",
        [
            lambda promotion, listed, new: promotion.products.add(new),
            lambda promotion, listed, new: promotion.products.remove(listed),
            lambda promotion, listed, new: promotion.products.clear(),
            lambda promotion, listed, new: promotion.excluded_products.add(new),
            lambda promotion, listed, new: promotion.categories.add(
                new.category
            ),
            lambda promotion, listed, new: new.promotions.add(promotion),
            lambda promotion, listed, new: listed.promotions.remove(promotion),
            lambda promotion, listed, new: listed.promotions.clear(),
            lambda promotion, listed, new: new.category.promotions.set(
                [promotion]
            ),
        ],
        ids=[
            "added",
            "removed",
            "cleared",
            "excluded",
            "category",
            "added-from-the-product",
            "removed-from-the-product",
            "cleared-from-the-product",
            "set-from-the-category",
        ],
    )
    def test_a_change_of_one_dates_the_promotion_and_marks_it(
        self, old, change
    ):
        [listed] = old.products.all()
        began = timezone.now()

        change(old, listed, ProductFactory(active=True))

        old.refresh_from_db()
        assert old.updated_at >= began
        assert offer_sync.claim_pending().promotions == {str(old.pk)}

    @pytest.mark.parametrize("how", ["remove", "clear"])
    def test_a_product_taken_off_from_its_own_side_is_marked(self, old, how):
        [listed] = old.products.all()

        if how == "remove":
            listed.promotions.remove(old)
        else:
            listed.promotions.clear()

        assert offer_sync.claim_pending().products == {str(listed.pk)}

    def test_a_save_of_the_same_list_changes_nothing(self, old):
        before = Promotion.objects.get(pk=old.pk).updated_at

        old.products.set(old.products.all())
        old.products.add(*old.products.all())

        assert Promotion.objects.get(pk=old.pk).updated_at == before


@pytest.mark.django_db
class TestCategoryTree:
    @pytest.fixture
    def tree(self):
        root, other = ProductCategoryFactory(), ProductCategoryFactory()
        child = ProductCategoryFactory(parent=root)
        below = ProductCategoryFactory(parent=child)
        ProductFactory(active=True, category=other)
        products = {
            ProductFactory(active=True, category=category).pk
            for category in (child, below)
        }
        promotion = _promotion(target_scope=TargetScope.CATEGORIES)
        promotion.categories.set([other])
        offer_sync.settle_marks(offer_sync.claim_pending())
        return child, other, products

    def _marked(self) -> set[int]:
        claimed = offer_sync.claim_pending()
        offer_sync.settle_marks(claimed)
        return {int(pk) for pk in claimed.products}

    def test_a_moved_one_marks_the_products_of_its_branch(self, tree):
        child, other, products = tree

        for parent in (other, None):
            child = ProductCategory.objects.get(pk=child.pk)
            child.parent = parent
            child.save()
            assert self._marked() == products

    def test_a_deleted_one_marks_the_products_of_its_branch(self, tree):
        child, _other, products = tree

        ProductCategory.objects.get(pk=child.pk).delete()

        assert self._marked() >= products

    def test_a_save_that_moves_nothing_marks_nothing(self, tree):
        child, _other, _products = tree
        child = ProductCategory.objects.get(pk=child.pk)
        child.sort_order += 1
        child.active = False
        child.save()

        assert self._marked() == set()

    def test_nothing_is_marked_while_no_promotion_lists_a_category(self, tree):
        child, other, _products = tree
        Promotion.objects.get().categories.clear()
        offer_sync.settle_marks(offer_sync.claim_pending())
        child = ProductCategory.objects.get(pk=child.pk)
        child.parent = other
        child.save()

        assert self._marked() == set()


@pytest.mark.django_db
class TestPublishedCodes:
    """The promotion's products are refreshed when its first code that
    everybody may be shown appears and when the last one goes."""

    @pytest.fixture
    def promotion(self):
        promotion = _promotion(trigger=PromotionTrigger.CODE)
        promotion.products.set([ProductFactory(active=True)])
        offer_sync.settle_marks(offer_sync.claim_pending())
        return promotion

    @pytest.fixture(autouse=True)
    def marked(self, scheduled):
        """The promotions marked since the last look."""

        def look() -> set[str]:
            claimed = offer_sync.claim_pending()
            offer_sync.settle_marks(claimed)
            # The index is told only of the ones whose price moves.
            assert claimed.promotions == frozenset()
            return set(claimed.prices)

        return look

    def test_the_first_and_the_last(self, promotion, marked):
        marked()

        code = PromotionCodeFactory(promotion=promotion)
        assert marked() == {str(promotion.pk)}
        code.is_active = False
        code.save()
        assert marked() == {str(promotion.pk)}
        code.is_active = True
        code.save()
        assert marked() == {str(promotion.pk)}
        code.usage_limit = 1
        code.save()
        assert marked() == {str(promotion.pk)}
        code.usage_limit = 2
        code.save()
        assert marked() == {str(promotion.pk)}
        code.delete()
        assert marked() == {str(promotion.pk)}

    def test_all_of_them_deleted_together(self, promotion, marked):
        PromotionCodeFactory(promotion=promotion)
        PromotionCodeFactory(promotion=promotion)
        marked()

        PromotionCode.objects.filter(promotion=promotion).delete()

        assert marked() == {str(promotion.pk)}

    def test_a_save_that_publishes_nothing_marks_nothing(
        self, promotion, marked
    ):
        code = PromotionCodeFactory(promotion=promotion)
        marked()

        code.save()
        PromotionCodeFactory(promotion=promotion).delete()
        PromotionCodeFactory(promotion=promotion, usage_limit=1).delete()
        PromotionCodeFactory(
            promotion=promotion, assigned_to_email="vip@example.test"
        ).delete()

        assert marked() == set()

    def test_a_code_moved_to_another_promotion_marks_both(
        self, promotion, marked
    ):
        code = PromotionCodeFactory(promotion=promotion)
        other = _promotion(trigger=PromotionTrigger.CODE)
        offer_sync.settle_marks(offer_sync.claim_pending())

        code.promotion = other
        code.save()

        assert marked() == {str(promotion.pk), str(other.pk)}

    @pytest.mark.parametrize(
        "terms",
        [
            {"min_quantity": 2},
            {"first_order_only": True},
            {"trigger": PromotionTrigger.AUTOMATIC},
        ],
        ids=["condition", "first-order", "automatic"],
    )
    def test_a_code_that_lowers_no_price_marks_nothing(self, marked, terms):
        promotion = _promotion(**{"trigger": PromotionTrigger.CODE, **terms})
        offer_sync.settle_marks(offer_sync.claim_pending())

        PromotionCodeFactory(promotion=promotion)

        assert marked() == set()

    def test_a_promotion_deleted_with_its_codes_marks_its_products(
        self, promotion
    ):
        PromotionCodeFactory(promotion=promotion)
        offer_sync.settle_marks(offer_sync.claim_pending())
        product_ids = set(promotion.products.values_list("pk", flat=True))

        promotion.delete()

        claimed = offer_sync.claim_pending()
        assert claimed.promotions == claimed.prices == frozenset()
        assert {int(pk) for pk in claimed.products} == product_ids

    def test_no_product_is_reindexed_for_one(
        self, promotion, reindexed, promotions_on
    ):
        """The page and the index show no price with a code."""
        PromotionCodeFactory(promotion=promotion)

        reindex_offer_products_task()

        [product] = promotion.products.all()
        assert product.offer_spells.count() == 1
        assert _ids(reindexed) == set()

    def test_no_product_is_reindexed_as_its_window_opens(
        self, promotion, reindexed, promotions_on
    ):
        PromotionCodeFactory(promotion=promotion)
        Promotion.objects.filter(pk=promotion.pk).update(
            starts_at=timezone.now() - timedelta(minutes=1)
        )

        reindex_offer_window_changes_task()

        [product] = promotion.products.all()
        assert product.offer_spells.count() == 1
        assert _ids(reindexed) == set()


@pytest.mark.django_db
class TestWindowSweep:
    def test_a_window_that_opened_since_the_last_run(self, reindexed):
        product = ProductFactory(active=True)
        now = timezone.now()
        opens = _promotion(starts_at=now - timedelta(minutes=2))
        opens.products.set([product])
        advance_sweep(offer_sync.WINDOW_SWEEP_NAME, now - timedelta(minutes=5))

        reindex_offer_window_changes_task()

        assert _ids(reindexed) == {product.id}

    def test_a_window_that_closed_since_the_last_run(self, reindexed):
        product = ProductFactory(active=True)
        now = timezone.now()
        closes = _promotion(
            starts_at=now - timedelta(days=1),
            ends_at=now - timedelta(minutes=1),
        )
        closes.products.set([product])
        advance_sweep(offer_sync.WINDOW_SWEEP_NAME, now - timedelta(minutes=5))

        reindex_offer_window_changes_task()

        assert _ids(reindexed) == {product.id}

    def test_an_edge_already_swept_is_not_repeated(self, reindexed):
        product = ProductFactory(active=True)
        now = timezone.now()
        opens = _promotion(starts_at=now - timedelta(minutes=2))
        opens.products.set([product])
        advance_sweep(offer_sync.WINDOW_SWEEP_NAME, now - timedelta(minutes=5))

        reindex_offer_window_changes_task()
        reindexed.reset_mock()
        reindex_offer_window_changes_task()

        assert _ids(reindexed) == set()

    def test_an_edge_in_the_future_waits(self, reindexed):
        product = ProductFactory(active=True)
        later = _promotion(starts_at=timezone.now() + timedelta(hours=1))
        later.products.set([product])

        reindex_offer_window_changes_task()

        assert _ids(reindexed) == set()

    def test_an_inactive_promotion_has_no_edge_to_report(self, reindexed):
        product = ProductFactory(active=True)
        off = _promotion(
            is_active=False, starts_at=timezone.now() - timedelta(minutes=1)
        )
        off.products.set([product])

        reindex_offer_window_changes_task()

        assert _ids(reindexed) == set()

    def test_a_stores_first_sweep_looks_back_a_day(self, reindexed):
        product = ProductFactory(active=True)
        opens = _promotion(starts_at=timezone.now() - timedelta(hours=3))
        opens.products.set([product])

        reindex_offer_window_changes_task()

        assert _ids(reindexed) == {product.id}

    def test_the_cursor_does_not_move_when_the_reindex_fails(self, reindexed):
        product = ProductFactory(active=True)
        opens = _promotion(starts_at=timezone.now() - timedelta(minutes=2))
        opens.products.set([product])
        reindexed.side_effect = RuntimeError("meili down")

        with pytest.raises(RuntimeError):
            offer_sync.refresh_window_changes()

        assert not SweepCursor.objects.filter(
            name=offer_sync.WINDOW_SWEEP_NAME
        ).exists()


def test_the_beat_entry_fans_out_per_tenant():
    entry = settings.CELERY_BEAT_SCHEDULE["reindex-offer-window-changes"]

    assert entry["task"] == "tenant.tasks.fanout_reindex_offer_window_changes"
    assert entry["schedule"] == crontab(minute="*/5")
