"""Keep what derives from promotions in step with them.

``on_offer`` (the search index) and the consumer price a product is
offered at (``product.pricing.service``: price spells and the Omnibus
reduction episode) both derive from promotions, so they can go stale
without any Product being saved: an admin edits a promotion, a window
opens or closes, a usage limit is reached. Three producers feed one
coalescing queue:

* ``promotion.signals`` — a promotion, its scope, its usage, or a code of
  it that everybody may be shown changed;
* ``reindex_offer_window_changes_task`` (beat, every 5 minutes) — a
  ``starts_at`` / ``ends_at`` passed since the last run.

The last two save no promotion, so nothing that listens to ``post_save``
notices that shoppers are told of an offer or no longer are:
:func:`announce_listing_change` says it.

Producers only record *what may have changed*: promotion ids, or product
ids when the old scope must be captured before it disappears (for a
promotion on the whole order, a mark on the whole catalogue). One task
runs ``REINDEX_DELAY_SECONDS`` after the first mark and drains
everything, so an admin save that fires a dozen signals refreshes once:
the price records first, then the index documents built from them.
The sets live in the cache, scoped per schema by its key function, like
``core.cache.invalidation``.

The two celery tasks keep their ``reindex_*`` names: renaming a task
strands the messages an older worker still has queued.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.dispatch import Signal
from django.utils import timezone
from django_tenants.utils import schema_context

from core.cache.invalidation import mark_surface_stale
from core.sweeps import advance_sweep, sweep_start
from product import signals as product_signals
from product.models.product import Product
from product.pricing.service import BATCH_SIZE, sync_product_prices
from promotion.enum import PromotionTrigger
from promotion.models import Promotion, PromotionCode
from promotion.offers import (
    OFFERS_PRICE,
    any_order_wide,
    scope_product_ids,
)
from tenant.celery import dispatch_on_commit
lazy from promotion.tasks import reindex_offer_products_task

logger = logging.getLogger(__name__)

#: How long marks are gathered before the one reindex runs.
REINDEX_DELAY_SECONDS = 15

#: How far back a store's very first window sweep looks. Reindexing is
#: idempotent, so a generous window costs a few extra documents.
FIRST_WINDOW = timedelta(days=1)

#: The window sweep's name in ``core.models.SweepCursor``.
WINDOW_SWEEP_NAME = "promotion-offer-window"

_PENDING_PROMOTIONS_KEY = "promotion-offer:pending-promotions"
_PENDING_PRODUCTS_KEY = "promotion-offer:pending-products"
_PENDING_CATALOGUE_KEY = "promotion-offer:pending-catalogue"
_SCHEDULED_KEY = "promotion-offer:scheduled"

_SCHEDULED_TIMEOUT = REINDEX_DELAY_SECONDS * 6


#: Sent when a promotion entered or left what shoppers are told of and no
#: promotion was saved. ``sender`` is ``Promotion``, ``promotion_ids`` which.
listing_changed = Signal()


def announce_listing_change(promotion_ids: Iterable[int]) -> None:
    """Purge what shows these promotions, as a save of one would."""
    mark_surface_stale("promotions")
    listing_changed.send(sender=Promotion, promotion_ids=list(promotion_ids))


def queue_refresh(
    *,
    promotion_ids: Iterable[int] = (),
    product_ids: Iterable[int] = (),
    whole_catalogue: bool = False,
) -> None:
    """Mark promotions, products or every product's price for a refresh once
    this transaction commits."""
    marks = {
        _PENDING_PROMOTIONS_KEY: [str(pk) for pk in promotion_ids],
        _PENDING_PRODUCTS_KEY: [str(pk) for pk in product_ids],
        # Each mark its own: a run that settles one leaves a later one, which
        # may have been claimed meanwhile, to the run that claimed it.
        _PENDING_CATALOGUE_KEY: [uuid4().hex] if whole_catalogue else [],
    }
    if not any(marks.values()):
        return
    schema_name = getattr(connection, "schema_name", "public")
    transaction.on_commit(lambda: _enqueue(schema_name, marks))


def queue_code_refresh(
    promotion_ids: Iterable[int], *, code_ids: Iterable[int]
) -> None:
    """Refresh the products of promotions whose codes *code_ids* a shopper
    may be shown from now on, or not any longer.

    What a product is offered at with a code (``load_price_promotions``)
    moves with a promotion's first such code and its last. So one that has
    another, or that lowers no price by itself, is left alone: for a code on
    the whole order the refresh goes over every product.
    """
    another = (
        PromotionCode.objects.publishable()
        .filter(promotion_id=OuterRef("pk"))
        .exclude(pk__in=list(code_ids))
    )
    queue_refresh(
        promotion_ids=Promotion.objects.filter(
            OFFERS_PRICE,
            ~Exists(another),
            pk__in=list(promotion_ids),
            trigger=PromotionTrigger.CODE,
        ).values_list("pk", flat=True)
    )


def _enqueue(schema_name: str, marks: dict[str, list[str]]) -> None:
    # ``promotion.tasks`` imports this module, so its import is lazy.
    try:
        with schema_context(schema_name):
            _add_marks(marks)
            _schedule(schema_name)
    except Exception:
        # Runs in an on_commit hook: an exception has no caller, and the
        # write that triggered it already succeeded. The nightly syncs
        # (Meilisearch, price episodes) repair whatever this drops.
        logger.exception(
            "Offer refresh could not be queued for schema=%s; on_offer "
            "and promotion prices stay stale until the next nightly sync",
            schema_name,
        )


def _schedule(schema_name: str) -> None:
    """One task per window: the flag is cleared when it starts."""
    if cache.add(_SCHEDULED_KEY, True, timeout=_SCHEDULED_TIMEOUT):
        dispatch_on_commit(
            reindex_offer_products_task,
            countdown=REINDEX_DELAY_SECONDS,
            schema_name=schema_name,
        )


def _add_marks(marks: dict[str, list[str]]) -> None:
    for key, members in marks.items():
        if members:
            cache.add_to_set(
                key, members, timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS
            )


@dataclass(frozen=True)
class ClaimedMarks:
    """The marks one reindex run took: they stay recoverable in Redis until
    :func:`settle_marks`, so a run that is cancelled, killed or fails leaves
    them to the next one."""

    promotions: frozenset[str]
    products: frozenset[str]
    catalogue: frozenset[str]

    def whole_catalogue(self) -> bool:
        """Whether any mark can have moved the price of every product."""
        return bool(self.catalogue) or any_order_wide(
            int(pk) for pk in self.promotions
        )

    def product_ids(self) -> set[int]:
        """Product ids to reindex for every mark claimed."""
        return {int(pk) for pk in self.products} | scope_product_ids(
            int(pk) for pk in self.promotions
        )


def claim_pending() -> ClaimedMarks:
    """Claim every mark queued in this schema, and any an earlier run left."""
    cache.delete(_SCHEDULED_KEY)
    return ClaimedMarks(
        promotions=cache.claim_set(
            _PENDING_PROMOTIONS_KEY,
            timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS,
        ),
        products=cache.claim_set(
            _PENDING_PRODUCTS_KEY,
            timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS,
        ),
        catalogue=cache.claim_set(
            _PENDING_CATALOGUE_KEY,
            timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS,
        ),
    )


def settle_marks(claimed: ClaimedMarks) -> None:
    """The claimed marks are reindexed: drop them."""
    cache.settle_claim(_PENDING_PROMOTIONS_KEY, claimed.promotions)
    cache.settle_claim(_PENDING_PRODUCTS_KEY, claimed.products)
    cache.settle_claim(_PENDING_CATALOGUE_KEY, claimed.catalogue)


def refresh_products(product_ids: Iterable[int]) -> int:
    """Re-record the consumer price of ``product_ids``, then reindex them.

    The price records come first: the index documents carry
    ``prior_price`` and ``announced_discount_percent``, which the records
    decide. Returns the number of index documents dispatched.
    """

    ids = set(product_ids)
    sync_product_prices(ids)
    return product_signals.reindex_products_by_pk(ids)


def refresh_catalogue() -> int:
    """Re-record every product's consumer price, and queue the ones whose
    price moved to be reindexed. Returns how many did.

    A batch at a time, each marked before its prices commit: a run killed
    right after them leaves the marks to the window sweep's next run
    (:func:`refresh_window_changes`). Another catalogue run would find the
    prices in line and the products unmoved. A product already in line costs
    one comparison and writes nothing.
    """
    product_ids = list(
        Product._base_manager.order_by("pk").values_list("pk", flat=True)
    )
    moved = 0
    for start in range(0, len(product_ids), BATCH_SIZE):
        with transaction.atomic():
            changed = sync_product_prices(
                product_ids[start : start + BATCH_SIZE]
            )
            _add_marks({_PENDING_PRODUCTS_KEY: [str(pk) for pk in changed]})
        moved += len(changed)
    if moved:
        # Once, at the end: a run started before this one has settled its
        # marks would go over the whole catalogue again.
        _schedule(connection.schema_name)
    return moved


def refresh_window_changes(now: datetime | None = None) -> set[int]:
    """Refresh the products whose promotion window opened or closed.

    A promotion goes live at ``starts_at`` and dies at ``ends_at``
    (``PromotionQuerySet.live``: ``starts_at <= now < ends_at``), so an
    edge in ``(cursor, now]`` is a status change. The cursor only moves
    after the refresh ran; a crash in between repeats the window next run
    instead of skipping it.
    """
    now = now or timezone.now()
    if cache.has_key(_PENDING_PRODUCTS_KEY):
        # Queued a moment ago, or left by a run that was killed.
        _schedule(connection.schema_name)
    cursor = sweep_start(WINDOW_SWEEP_NAME, now, FIRST_WINDOW)
    crossed = list(
        Promotion.objects.filter(is_active=True)
        .filter(
            Q(starts_at__gt=cursor, starts_at__lte=now)
            | Q(ends_at__gt=cursor, ends_at__lte=now)
        )
        .values_list("pk", flat=True)
    )
    product_ids = scope_product_ids(crossed)
    refresh_products(product_ids)
    if any_order_wide(crossed):
        refresh_catalogue()
    if crossed:
        # The cached offers listing and the pages would keep advertising a
        # promotion that ended, or hide one that began.
        announce_listing_change(crossed)
    advance_sweep(WINDOW_SWEEP_NAME, now)
    return product_ids
