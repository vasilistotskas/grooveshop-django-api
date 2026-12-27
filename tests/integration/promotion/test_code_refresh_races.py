"""Two staff change the codes of one promotion at once, on two real
connections: its products are marked for a new price whichever commits last."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection, transaction
from django_tenants.utils import schema_context

from promotion import offer_sync
from promotion.enum import PromotionTrigger, TargetScope
from promotion.factories.promotion import (
    PromotionCodeFactory,
    PromotionFactory,
)
from promotion.models import Promotion, PromotionCode
from promotion.tasks import reindex_offer_products_task
from tests.utils.concurrency import START_TIMEOUT_SECONDS, in_thread

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    with patch.object(reindex_offer_products_task, "apply_async"):
        yield
    cache.clear()


@pytest.fixture
def promotion() -> Promotion:
    return PromotionFactory(
        trigger=PromotionTrigger.CODE, target_scope=TargetScope.PRODUCTS
    )


def _marked() -> set[str]:
    claimed = offer_sync.claim_pending()
    offer_sync.settle_marks(claimed)
    return set(claimed.prices)


def _publish(code: PromotionCode, published: bool) -> None:
    code.is_active = published
    code.save()


@pytest.mark.parametrize("published", [False, True])
def test_two_codes_changed_at_once(promotion, published):
    """Its last two withdrawn, or its first two published. Neither sees the
    other's change while it makes its own."""
    first, second = (
        PromotionCodeFactory(promotion=promotion, is_active=not published)
        for _ in range(2)
    )
    _marked()
    schema = connection.schema_name
    changed, may_commit = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def other_staff() -> None:
        with schema_context(schema), transaction.atomic():
            _publish(second, published)
            changed.set()
            assert may_commit.wait(START_TIMEOUT_SECONDS)

    other = in_thread(other_staff, failures)
    assert changed.wait(START_TIMEOUT_SECONDS), failures
    _publish(first, published)
    may_commit.set()
    other.finish(START_TIMEOUT_SECONDS)

    assert failures == []
    assert _marked() == {str(promotion.pk)}


@pytest.mark.parametrize("published", [False, True])
def test_both_commit_before_either_looks_again(promotion, published):
    """After its commit each sees the other's change too."""
    first, second = (
        PromotionCodeFactory(promotion=promotion, is_active=not published)
        for _ in range(2)
    )
    _marked()
    schema = connection.schema_name
    changed, may_commit, committed, may_look = (
        threading.Event() for _ in range(4)
    )
    failures: list[BaseException] = []

    def hold() -> None:
        committed.set()
        assert may_look.wait(START_TIMEOUT_SECONDS)

    def other_staff() -> None:
        with schema_context(schema), transaction.atomic():
            # Before the hooks of the change itself.
            transaction.on_commit(hold)
            _publish(second, published)
            changed.set()
            assert may_commit.wait(START_TIMEOUT_SECONDS)

    other = in_thread(other_staff, failures)
    assert changed.wait(START_TIMEOUT_SECONDS), failures
    with transaction.atomic():
        _publish(first, published)
        may_commit.set()
        assert committed.wait(START_TIMEOUT_SECONDS), failures
    may_look.set()
    other.finish(START_TIMEOUT_SECONDS)

    assert failures == []
    assert _marked() == {str(promotion.pk)}


def test_one_that_leaves_another_published_marks_nothing(promotion):
    first, _other = (
        PromotionCodeFactory(promotion=promotion) for _ in range(2)
    )
    _marked()

    _publish(first, False)

    assert _marked() == set()
