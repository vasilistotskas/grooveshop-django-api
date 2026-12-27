"""``CustomCache.claim_set``: work handed over through a Redis set stays
recoverable until the claimer settles it.

Callers: the batched cache purge (``core.cache.invalidation``), the offer
reindex (``promotion.offer_sync``) and the builder page purge
(``builder.data_purge``). A plain read-and-delete lost the work whenever the
task died after it (a lost broker connection cancels a running task, a
SIGKILL ends it after the grace period, a node is lost)."""

from __future__ import annotations

from unittest import mock

import pytest
from django.core.cache import cache

from builder import data_purge
from promotion import offer_sync
from promotion.tasks import reindex_offer_products_task

KEY = "test-claim-set"


@pytest.fixture(autouse=True)
def clean_cache(db):
    cache.clear()
    yield
    cache.clear()


def test_a_claim_returns_what_is_pending_and_empties_it():
    cache.add_to_set(KEY, ["a", "b"], timeout=60)

    assert cache.claim_set(KEY, timeout=60) == {"a", "b"}
    assert cache.set_members(KEY) == frozenset()


def test_an_unsettled_claim_comes_back_with_the_next_claim():
    cache.add_to_set(KEY, ["a"], timeout=60)
    cache.claim_set(KEY, timeout=60)
    cache.add_to_set(KEY, ["b"], timeout=60)

    assert cache.claim_set(KEY, timeout=60) == {"a", "b"}


def test_settling_drops_only_what_was_claimed():
    cache.add_to_set(KEY, ["a"], timeout=60)
    claimed = cache.claim_set(KEY, timeout=60)
    cache.add_to_set(KEY, ["b"], timeout=60)
    cache.settle_claim(KEY, claimed)

    assert cache.claim_set(KEY, timeout=60) == {"b"}


def test_a_claim_of_nothing_is_empty():
    assert cache.claim_set(KEY, timeout=60) == frozenset()
    cache.settle_claim(KEY, [])


def test_an_offer_reindex_killed_mid_run_is_redone():
    offer_sync._add_marks({offer_sync._PENDING_PRODUCTS_KEY: ["7"]})

    with mock.patch(
        "promotion.offer_sync.refresh_products",
        side_effect=SystemExit("worker terminated"),
    ):
        with pytest.raises(SystemExit):
            reindex_offer_products_task()

    with mock.patch(
        "promotion.offer_sync.refresh_products", return_value=0
    ) as refresh:
        reindex_offer_products_task()
        refresh.assert_called_once_with({7})
        reindex_offer_products_task()
        assert refresh.call_args.args[0] == set()


def test_builder_documents_stay_claimed_until_settled():
    cache.add_to_set(data_purge.QUEUE.key, ["page:a", "page:b"], timeout=60)

    claimed = data_purge.QUEUE.claim()
    assert claimed == [["page:a", "page:b"]]
    assert data_purge.QUEUE.claim() == claimed

    data_purge.QUEUE.settle(["page:a"])
    assert data_purge.QUEUE.claim() == [["page:b"]]
