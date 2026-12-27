"""Keep what derives from promotions in step with them.

``on_offer`` (the search index), the consumer price a product is
offered at and the lower one everybody is offered beside it
(``product.pricing.service``: price spells, offer spells and the Omnibus
reduction episode) all derive from promotions, so they can go stale
without any Product being saved: an admin edits a promotion, a window
opens or closes, a usage limit is reached. Two producers feed one
coalescing queue:

* ``promotion.signals`` — a promotion, its scope, its usage, a code of
  it that everybody may be shown, or the category tree it covers changed;
* ``reindex_offer_window_changes_task`` (beat, every 5 minutes) — a
  ``starts_at`` / ``ends_at`` passed since the last run.

A usage limit and a window save no promotion, so nothing that listens to
``post_save`` notices that shoppers are told of an offer or no longer are:
:func:`announce_listing_change` says it.

Producers only record *what may have changed*: promotion ids, or product
ids when the old scope must be captured before it disappears. One task
runs ``REINDEX_DELAY_SECONDS`` after the first mark and drains
everything, so an admin save that fires a dozen signals refreshes once:
the price records first, then the index documents built from them.
The sets live in the cache, scoped per schema by its key function, like
``core.cache.invalidation``.

**Every product's price** (a promotion on the whole order, the nightly
reconciliation, promotions switched off or on, a release that changes what a
price counts) is recorded by one run at a time in each store
(:func:`request_catalogue_run`): a lease, and a task for each slice of the
products that queues the next, so that other tasks get their turn between
two. What is asked meanwhile waits for the run to end and starts one more.

The celery tasks keep their ``reindex_*`` names: renaming a task
strands the messages an older worker still has queued.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.dispatch import Signal
from django.utils import timezone
from django_tenants.utils import schema_context
from redis.exceptions import LockError
from redis.lock import Lock

from core.cache.invalidation import mark_surface_stale
from core.sweeps import advance_sweep, sweep_start
from product import signals as product_signals
from product.models.product import Product
from product.pricing.service import BATCH_SIZE, sync_product_prices
from promotion.enum import PromotionTrigger
from promotion.models import Promotion, PromotionCode
from promotion.offer_periods import (
    forget_unread_periods,
    note_recorded_until,
    note_run_started,
    record_offer_periods,
    run_started_at,
)
from promotion.offers import (
    OFFERS_PRICE,
    any_order_wide,
    scope_product_ids,
)
from tenant.celery import dispatch_on_commit
lazy from promotion.tasks import (
    record_catalogue_prices_task,
    reindex_offer_products_task,
)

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
_PENDING_PRICES_KEY = "promotion-offer:pending-prices"
_PENDING_CATALOGUE_KEY = "promotion-offer:pending-catalogue"
_SCHEDULED_KEY = "promotion-offer:scheduled"

_SCHEDULED_TIMEOUT = REINDEX_DELAY_SECONDS * 6

#: Products one task of a catalogue run records: a few seconds' work.
CATALOGUE_SLICE = 20 * BATCH_SIZE

#: Held from the start of a catalogue run to its end, by one slice after the
#: other. It outlasts any task, so it ends by itself only for a run that was
#: killed, and the window sweep then starts that one again.
_CATALOGUE_LEASE_KEY = "promotion-offer:catalogue-run"
_CATALOGUE_LEASE_SECONDS = settings.CELERY_TASK_TIME_LIMIT


#: Sent when a promotion entered or left what shoppers are told of and no
#: promotion was saved. ``sender`` is ``Promotion``, ``promotion_ids`` which.
listing_changed = Signal()


def announce_listing_change(promotion_ids: Iterable[int]) -> None:
    """Purge what shows these promotions, as a save of one would."""
    mark_surface_stale("promotions")
    listing_changed.send(sender=Promotion, promotion_ids=list(promotion_ids))


#: The stores whose offers the current transaction changed. Thread-local, as
#: a transaction belongs to a connection.
_changed_in = threading.local()


def note_offers() -> None:
    """Have what this store offers noted, with the moment, once this
    transaction commits (``promotion.offer_periods``): once, however many
    changes it makes. What fails is logged, and the next run makes up for
    it."""
    schema_name = connection.schema_name
    schemas: set[str] = vars(_changed_in).setdefault("schemas", set())
    schemas.add(schema_name)

    def note() -> None:
        if schema_name not in schemas:
            return
        schemas.discard(schema_name)
        with schema_context(schema_name):
            record_offer_periods()

    transaction.on_commit(note, robust=True)


def _note_missed_offers() -> None:
    """Note what no change did, before a run. The run records it from now on,
    but what everybody was offered before is lost, so it is said."""
    if missed := record_offer_periods():
        logger.warning(
            "Offers: a change of promotions %s was not noted when it was "
            "made; their prices are recorded from now on",
            sorted(missed),
        )


def queue_refresh(
    *,
    promotion_ids: Iterable[int] = (),
    product_ids: Iterable[int] = (),
    price_promotion_ids: Iterable[int] = (),
    whole_catalogue: bool = False,
) -> None:
    """Mark promotions, products or every product's price for a refresh once
    this transaction commits.

    *price_promotion_ids* are promotions whose products only have a price to
    record: the index is told of the ones whose price moved, not of them all.
    """
    marks = {
        _PENDING_PROMOTIONS_KEY: [str(pk) for pk in promotion_ids],
        _PENDING_PRODUCTS_KEY: [str(pk) for pk in product_ids],
        _PENDING_PRICES_KEY: [str(pk) for pk in price_promotion_ids],
        _PENDING_CATALOGUE_KEY: [_catalogue_mark()] if whole_catalogue else [],
    }
    if not any(marks.values()):
        return
    # Before the marks: the run they start reads what is noted.
    note_offers()
    _mark(marks)


def _mark(marks: dict[str, list[str]]) -> None:
    if any(marks.values()):
        schema_name = connection.schema_name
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

    Whether it has another is asked now and again after the commit. Of two
    transactions that withdraw its last two codes at once, each still sees the
    other's now; of two that publish its first two, each sees both after.
    """
    another = (
        PromotionCode.objects.publishable()
        .filter(promotion_id=OuterRef("pk"))
        .exclude(pk__in=list(code_ids))
    )
    moved = Promotion.objects.filter(
        OFFERS_PRICE,
        ~Exists(another),
        pk__in=list(promotion_ids),
        trigger=PromotionTrigger.CODE,
    ).values_list("pk", flat=True)
    schema_name = connection.schema_name

    def mark_moved() -> None:
        _mark({_PENDING_PRICES_KEY: [str(pk) for pk in moved.all()]})

    def ask_again() -> None:
        with schema_context(schema_name):
            mark_moved()

    note_offers()
    mark_moved()
    # The change is made: what fails here is logged, and the nightly run
    # repairs it.
    transaction.on_commit(ask_again, robust=True)


def queue_limit_refresh(promotion_id: int) -> None:
    """Refresh the products of a promotion whose uses reached its total limit,
    or are below it again.

    An automatic one also decides which products are on offer, so they are
    all reindexed. One with a code only has a price to record, if it lowers
    any.
    """
    limited = Promotion.objects.filter(pk=promotion_id)
    queue_refresh(
        promotion_ids=limited.automatic().values_list("pk", flat=True),
        price_promotion_ids=limited.filter(
            OFFERS_PRICE, trigger=PromotionTrigger.CODE
        ).values_list("pk", flat=True),
    )


def _catalogue_mark() -> str:
    """Each its own: a run settles those it started for, and leaves one made
    meanwhile to the run after it."""
    return uuid4().hex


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
    prices: frozenset[str]

    def order_wide(self) -> bool:
        """Whether one of the promotions can have moved every price."""
        return any_order_wide(int(pk) for pk in self.promotions | self.prices)

    def product_ids(self) -> set[int]:
        """Product ids to record and reindex, moved or not."""
        return {int(pk) for pk in self.products} | scope_product_ids(
            int(pk) for pk in self.promotions
        )

    def price_product_ids(self) -> set[int]:
        """Product ids to record, and reindex if their price moves."""
        return scope_product_ids(int(pk) for pk in self.prices)


def claim_pending() -> ClaimedMarks:
    """Claim every mark queued in this schema, and any an earlier run left."""
    cache.delete(_SCHEDULED_KEY)
    return ClaimedMarks(
        promotions=_claim(_PENDING_PROMOTIONS_KEY),
        products=_claim(_PENDING_PRODUCTS_KEY),
        prices=_claim(_PENDING_PRICES_KEY),
    )


def _claim(key: str) -> frozenset[str]:
    return cache.claim_set(key, timeout=settings.DEFERRED_WORK_SET_TTL_SECONDS)


def settle_marks(claimed: ClaimedMarks) -> None:
    """The claimed marks are reindexed: drop them."""
    cache.settle_claim(_PENDING_PROMOTIONS_KEY, claimed.promotions)
    cache.settle_claim(_PENDING_PRODUCTS_KEY, claimed.products)
    cache.settle_claim(_PENDING_PRICES_KEY, claimed.prices)


def drain_pending() -> tuple[int, int]:
    """Do what every mark queued in this schema asks for. Returns the number
    of products named by one and of index documents dispatched."""
    _note_missed_offers()
    claimed = claim_pending()
    product_ids = claimed.product_ids()
    documents = refresh_products(product_ids)
    price_ids = claimed.price_product_ids() - product_ids
    record_prices(sorted(price_ids))
    if claimed.order_wide():
        _add_marks({_PENDING_CATALOGUE_KEY: [_catalogue_mark()]})
    settle_marks(claimed)
    start_catalogue_run()
    return len(product_ids | price_ids), documents


def refresh_products(product_ids: Iterable[int]) -> int:
    """Re-record the consumer price of ``product_ids``, then reindex them.

    The price records come first: the index documents carry
    ``prior_price`` and ``announced_discount_percent``, which the records
    decide. All of them are reindexed: ``on_offer`` can have moved without
    the price. Returns the number of index documents dispatched.
    """

    ids = set(product_ids)
    sync_product_prices(ids)
    return product_signals.reindex_products_by_pk(ids)


def record_prices(product_ids: Sequence[int]) -> int:
    """Re-record the consumer price of *product_ids*, and queue the ones
    whose page shows another price now to be reindexed. Returns how many do.

    A batch at a time, each marked before its prices commit: a run killed
    right after them leaves the marks to the window sweep's next run
    (:func:`refresh_window_changes`). Another run would find the prices in
    line and the products unmoved. A product already in line costs one
    comparison and writes nothing.
    """
    moved = 0
    for ids in batched(product_ids, BATCH_SIZE, strict=False):
        with transaction.atomic():
            changed = sync_product_prices(ids)
            _add_marks({_PENDING_PRODUCTS_KEY: [str(pk) for pk in changed]})
        moved += len(changed)
    if moved:
        _schedule(connection.schema_name)
    return moved


def request_catalogue_run() -> None:
    """Have every product's price recorded again: now, or once the run under
    way ends, which may have passed products already."""
    _add_marks({_PENDING_CATALOGUE_KEY: [_catalogue_mark()]})
    start_catalogue_run()


def start_catalogue_run() -> bool:
    """Start the run that was asked for, or left by one that was killed, when
    none is under way. Returns whether it did."""
    while True:
        token = uuid4().hex
        lease = _catalogue_lease()
        if not lease.acquire(token=token):
            return False
        # Only the holder claims, so what is in flight is a killed run's.
        marks = _claim(_PENDING_CATALOGUE_KEY)
        if marks:
            # Compared before the moment that says so.
            compared_at = timezone.now()
            try:
                _note_missed_offers()
            except Exception:
                # The marks stay claimed: the next sweep starts it again.
                lease.release()
                raise
            note_run_started(compared_at)
            _queue_slice(token, sorted(marks), after=0)
            return True
        lease.release()
        if not cache.set_members(_PENDING_CATALOGUE_KEY):
            return False
        # Asked for while the lease was held here, so it started none.


def record_catalogue_slice(token: str, marks: list[str], after: int) -> int:
    """Record the prices of the products that follow *after*, then queue the
    next slice, or end the run. Returns how many pages show another price.

    The lease goes to the next slice under a token of its own. So of two
    copies of one message (a redelivery) only the first goes on, and a slice
    that waited in the queue for longer than the lease leaves the products to
    the run that took it over.
    """
    lease = _catalogue_lease(token)
    if not lease.owned():
        logger.warning("Catalogue prices: the slice after %s is stale", after)
        return 0
    ids = list(
        Product._base_manager.filter(pk__gt=after)
        .order_by("pk")
        .values_list("pk", flat=True)[:CATALOGUE_SLICE]
    )
    moved = record_prices(ids)
    more = len(ids) == CATALOGUE_SLICE
    started_at = run_started_at()
    if not more:
        cache.settle_claim(_PENDING_CATALOGUE_KEY, marks)
    try:
        lease.release()
    except LockError:
        logger.warning("Catalogue prices: another run took over at %s", after)
        return moved
    if not more:
        # A run that a release before the cursor began says no start.
        if started_at is not None:
            note_recorded_until(started_at)
        start_catalogue_run()
        forget_unread_periods()
    elif _catalogue_lease().acquire(token=(following := uuid4().hex)):
        _queue_slice(following, marks, after=ids[-1])
    else:
        # In the moment it was free. That run claimed these marks too.
        logger.warning(
            "Catalogue prices: another run took over after %s", ids[-1]
        )
    return moved


def _catalogue_lease(token: str | None = None) -> Lock:
    return cache.lock(
        _CATALOGUE_LEASE_KEY, timeout=_CATALOGUE_LEASE_SECONDS, token=token
    )


def _queue_slice(token: str, marks: list[str], *, after: int) -> None:
    dispatch_on_commit(
        record_catalogue_prices_task,
        kwargs={"token": token, "marks": marks, "after": after},
        schema_name=connection.schema_name,
    )


def refresh_window_changes(now: datetime | None = None) -> set[int]:
    """Refresh the products whose promotion window opened or closed.

    A promotion goes live at ``starts_at`` and dies at ``ends_at``
    (``PromotionQuerySet.live``: ``starts_at <= now < ends_at``), so an
    edge in ``(cursor, now]`` is a status change. The cursor only moves
    after the refresh ran; a crash in between repeats the window next run
    instead of skipping it. A run over every product is only asked for here,
    so the cursor moves long before it ends and the next sweep asks for
    nothing more.
    """
    now = now or timezone.now()
    if cache.has_key(_PENDING_PRODUCTS_KEY):
        # Queued a moment ago, or left by a run that was killed.
        _schedule(connection.schema_name)
    cursor = sweep_start(WINDOW_SWEEP_NAME, now, FIRST_WINDOW)
    crossed = Promotion.objects.filter(is_active=True).filter(
        Q(starts_at__gt=cursor, starts_at__lte=now)
        | Q(ends_at__gt=cursor, ends_at__lte=now)
    )
    ids = dict(crossed.order_by("pk").values_list("pk", "trigger"))
    codes = {pk for pk in ids if ids[pk] == PromotionTrigger.CODE}
    product_ids = scope_product_ids(ids.keys() - codes)
    refresh_products(product_ids)
    price_ids = scope_product_ids(codes) - product_ids
    record_prices(sorted(price_ids))
    # Nothing was edited, so one that lowers no price moves none.
    if any_order_wide(
        crossed.filter(OFFERS_PRICE).values_list("pk", flat=True)
    ):
        _add_marks({_PENDING_CATALOGUE_KEY: [_catalogue_mark()]})
    if ids:
        # The cached offers listing and the pages would keep advertising a
        # promotion that ended, or hide one that began.
        announce_listing_change(ids)
    advance_sweep(WINDOW_SWEEP_NAME, now)
    start_catalogue_run()
    return product_ids | price_ids
