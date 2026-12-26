"""The run over every product's price (``promotion.offer_sync``): one at a
time in a store, a task for each slice, and one more for what was asked
meanwhile."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from core.models import SweepCursor
from product.factories import ProductFactory
from product.models.product import Product
from product.tasks import reevaluate_price_episodes
from promotion import offer_sync
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories.promotion import PromotionFactory
from promotion.models import Promotion
from promotion.tasks import (
    record_catalogue_prices_task,
    reindex_offer_products_task,
    reindex_offer_window_changes_task,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def products(monkeypatch) -> list[int]:
    monkeypatch.setattr(offer_sync, "CATALOGUE_SLICE", 2)
    ids = sorted(
        ProductFactory(num_images=0, num_reviews=0).pk for _ in range(5)
    )
    assert ids == list(
        Product._base_manager.order_by("pk").values_list("pk", flat=True)
    )
    return ids


class Queue:
    """The slices published and not run yet."""

    def __init__(self) -> None:
        self.waiting: list[dict[str, Any]] = []
        self.recorded: list[list[int]] = []

    def run(self, message: dict[str, Any] | None = None) -> None:
        record_catalogue_prices_task(**(message or self.waiting.pop(0)))

    def run_all(self) -> None:
        while self.waiting:
            self.run()


@pytest.fixture
def queue(products, monkeypatch) -> Queue:
    queue = Queue()
    record = offer_sync.record_prices

    def recording(ids):
        if ids:
            queue.recorded.append(list(ids))
        return record(ids)

    monkeypatch.setattr(offer_sync, "record_prices", recording)
    monkeypatch.setattr(
        record_catalogue_prices_task,
        "apply_async",
        lambda args=None, kwargs=None, **options: queue.waiting.append(kwargs),
    )
    return queue


def test_it_goes_over_every_product_a_slice_at_a_time(products, queue):
    offer_sync.request_catalogue_run()

    assert (len(queue.waiting), queue.recorded) == (1, [])
    queue.run()
    assert (len(queue.waiting), queue.recorded) == (1, [products[:2]])
    queue.run_all()
    assert queue.recorded == [products[:2], products[2:4], products[4:]]
    assert not offer_sync.start_catalogue_run()


def test_a_catalogue_that_fills_its_last_slice_ends_too(products, queue):
    products.append(ProductFactory(num_images=0, num_reviews=0).pk)

    offer_sync.request_catalogue_run()
    queue.run_all()

    assert queue.recorded == [products[:2], products[2:4], products[4:]]
    assert not offer_sync.start_catalogue_run()


def test_what_is_asked_meanwhile_starts_one_more_run_and_no_second(
    products, queue
):
    offer_sync.request_catalogue_run()
    queue.run()

    offer_sync.request_catalogue_run()
    reevaluate_price_episodes()
    offer_sync.request_catalogue_run()

    assert len(queue.waiting) == 1
    queue.run_all()
    assert [ids[:1] for ids in queue.recorded] == [
        [products[0]],
        [products[2]],
        [products[4]],
    ] * 2


def test_a_message_delivered_twice_goes_on_once(products, queue):
    offer_sync.request_catalogue_run()
    [message] = queue.waiting
    queue.run()

    queue.run(message)

    assert len(queue.waiting) == 1
    assert queue.recorded == [products[:2]]


def test_a_copy_that_ends_after_the_first_goes_no_further(
    products, queue, monkeypatch
):
    """Both were in the middle of the slice: only one queues the next."""
    offer_sync.request_catalogue_run()
    [message] = queue.waiting
    record = offer_sync.record_prices
    copies = iter([lambda: queue.run(message)])

    def interrupted(ids):
        next(copies, lambda: None)()
        return record(ids)

    monkeypatch.setattr(offer_sync, "record_prices", interrupted)
    queue.run()

    assert len(queue.waiting) == 1
    queue.run_all()
    assert queue.recorded == [
        products[:2],
        products[:2],
        products[2:4],
        products[4:],
    ]


def test_a_killed_run_is_started_again_by_the_sweep(products, queue):
    offer_sync.request_catalogue_run()
    queue.waiting.clear()
    # Its lease still stands: it may only be waiting in the queue.
    reindex_offer_window_changes_task()
    assert queue.waiting == []

    cache.lock(offer_sync._CATALOGUE_LEASE_KEY, timeout=1).redis.delete(
        cache.make_key(offer_sync._CATALOGUE_LEASE_KEY)
    )
    reindex_offer_window_changes_task()

    queue.run_all()
    assert queue.recorded == [products[:2], products[2:4], products[4:]]


def test_a_slice_that_outlasted_its_lease_leaves_the_rest_to_the_new_run(
    products, queue
):
    offer_sync.request_catalogue_run()
    [late] = queue.waiting
    queue.waiting.clear()
    cache.lock(offer_sync._CATALOGUE_LEASE_KEY, timeout=1).redis.delete(
        cache.make_key(offer_sync._CATALOGUE_LEASE_KEY)
    )
    offer_sync.start_catalogue_run()

    queue.run(late)

    assert queue.recorded == []
    queue.run_all()
    assert queue.recorded == [products[:2], products[2:4], products[4:]]


def test_a_run_that_takes_over_at_the_hand_over_is_logged(
    products, queue, monkeypatch, caplog
):
    """It starts in the moment between one slice's lease and the next's."""
    offer_sync.request_catalogue_run()
    [first] = queue.waiting
    queue.waiting.clear()
    lease_of = offer_sync._catalogue_lease

    def lease(token=None):
        lock = lease_of(token)
        if token == first["token"]:
            release = lock.release

            def released():
                release()
                offer_sync.start_catalogue_run()

            monkeypatch.setattr(lock, "release", released)
        return lock

    monkeypatch.setattr(offer_sync, "_catalogue_lease", lease)

    with caplog.at_level("WARNING", logger="promotion.offer_sync"):
        queue.run(first)

    assert [record.getMessage() for record in caplog.records] == [
        f"Catalogue prices: another run took over after {products[1]}"
    ]
    assert [message["after"] for message in queue.waiting] == [0]
    queue.run_all()
    assert queue.recorded == [
        products[:2],
        products[:2],
        products[2:4],
        products[4:],
    ]


def _order_wide(**fields: Any) -> Promotion:
    return PromotionFactory(
        **{
            "trigger": PromotionTrigger.AUTOMATIC,
            "target_scope": TargetScope.ORDER,
            "benefit_type": BenefitType.PERCENTAGE,
            "benefit_value": Decimal(10),
            **fields,
        }
    )


@pytest.fixture
def opened(products) -> Promotion:
    """One on the whole order whose window opened a minute ago."""
    with patch.object(reindex_offer_products_task, "apply_async"):
        promotion = _order_wide()
    offer_sync.settle_marks(offer_sync.claim_pending())
    Promotion.objects.filter(pk=promotion.pk).update(
        starts_at=timezone.now() - timedelta(minutes=1)
    )
    return promotion


def test_a_window_starts_one_run_however_many_sweeps_pass(
    products, opened, queue
):
    reindex_offer_window_changes_task()
    [cursor] = SweepCursor.objects.filter(name=offer_sync.WINDOW_SWEEP_NAME)
    assert cursor.position >= Promotion.objects.get().starts_at
    queue.run()

    reindex_offer_window_changes_task()
    queue.run_all()
    reindex_offer_window_changes_task()

    assert queue.waiting == []
    assert queue.recorded.count(products[:2]) == 1


@pytest.mark.parametrize(
    "terms",
    [
        {"benefit_type": BenefitType.FREE_SHIPPING},
        {"min_quantity": 2},
        {"first_order_only": True},
    ],
    ids=["free-shipping", "two-pieces", "first-order"],
)
def test_the_window_of_one_that_lowers_no_price_starts_none(
    opened, queue, terms
):
    Promotion.objects.update(**terms)

    reindex_offer_window_changes_task()

    assert queue.waiting == []


def test_a_change_of_one_on_the_whole_order_starts_a_run(products, queue):
    promotion = _order_wide()
    queue.run_all()
    queue.recorded.clear()
    promotion.benefit_value = Decimal(20)

    promotion.save()

    queue.run_all()
    assert products[:2] in queue.recorded
