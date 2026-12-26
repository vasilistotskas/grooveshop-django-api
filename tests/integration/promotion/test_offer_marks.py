"""What marks a promotion's products for a new price record: its lists, the
category tree they name, and the codes everybody may be shown.

As in ``test_offer_reindex``, the reindex entry point is patched and the task
that drains the marks is held.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from djmoney.money import Money
from extra_settings.models import Setting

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
from promotion.signals import (
    reindex_offer_on_order_canceled,
    remember_published_code,
)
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

    def test_a_code_not_saved_yet_costs_no_query(
        self, promotion, django_assert_num_queries
    ):
        with django_assert_num_queries(0):
            remember_published_code(PromotionCode, PromotionCode())


@pytest.mark.django_db
class TestTheTotalLimit:
    """Reached or freed, it ends or begins what a promotion offers. The index
    knows an automatic one (``on_offer``), and none with a code."""

    @pytest.fixture(params=["used", "deleted", "canceled"])
    def happens(self, request):
        """The use that reaches the limit, or one given back below it."""

        def happens(promotion: Promotion, code: PromotionCode | None) -> None:
            def use() -> PromotionRedemption:
                return PromotionRedemption.objects.create(
                    promotion=promotion,
                    code=code,
                    order=OrderFactory(
                        status=OrderStatus.PENDING,
                        payment_status=PaymentStatus.PENDING,
                    ),
                    amount=Money(1, "EUR"),
                )

            use()
            last = None if request.param == "used" else use()
            offer_sync.settle_marks(offer_sync.claim_pending())
            if last is None:
                use()
            elif request.param == "deleted":
                last.delete()
            else:
                Order.objects.filter(pk=last.order_id).update(
                    status=OrderStatus.CANCELED,
                    payment_status=PaymentStatus.CANCELED,
                    status_updated_at=timezone.now(),
                )
                last.order.refresh_from_db()
                reindex_offer_on_order_canceled(sender=Order, order=last.order)

        return happens

    def _marked(self) -> tuple[frozenset[str], frozenset[str]]:
        claimed = offer_sync.claim_pending()
        return claimed.promotions, claimed.prices

    def test_of_one_with_a_code_marks_its_prices_alone(self, happens):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE, usage_limit_total=2
        )

        happens(promotion, PromotionCodeFactory(promotion=promotion))

        assert self._marked() == (frozenset(), {str(promotion.pk)})

    def test_of_an_automatic_one_marks_its_products(self, happens):
        promotion = _promotion(usage_limit_total=2)

        happens(promotion, None)

        assert self._marked() == ({str(promotion.pk)}, frozenset())

    def test_of_a_code_that_lowers_no_price_marks_nothing(self, happens):
        promotion = _promotion(
            trigger=PromotionTrigger.CODE,
            usage_limit_total=2,
            first_order_only=True,
        )

        happens(promotion, PromotionCodeFactory(promotion=promotion))

        assert self._marked() == (frozenset(), frozenset())
