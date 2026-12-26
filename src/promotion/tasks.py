from __future__ import annotations

import logging

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import SEARCH_TRANSIENT_ERRORS
from promotion import offer_sync

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=SEARCH_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def reindex_offer_products_task() -> dict[str, int]:
    """Refresh the products whose promotions changed, in one pass.

    Re-records their consumer prices, then reindexes them, and starts the run
    over every product when one was asked for. Queued by
    ``promotion.offer_sync.queue_refresh`` a few seconds after the first
    change, so every change made meanwhile rides along.
    """

    products, documents = offer_sync.drain_pending()
    logger.info("Offer reindex: %s products, %s documents", products, documents)
    return {"products": products, "documents": documents}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=SEARCH_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def record_catalogue_prices_task(
    token: str, marks: list[str], after: int
) -> dict[str, int]:
    """Record the prices of one slice of the store's products, and queue the
    next: ``promotion.offer_sync.record_catalogue_slice``."""
    moved = offer_sync.record_catalogue_slice(token, marks, after)
    logger.info("Catalogue prices after %s: %s products moved", after, moved)
    return {"products": moved}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=SEARCH_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def reindex_offer_window_changes_task() -> dict[str, int]:
    """Refresh the products a promotion window just opened or closed on.

    Nothing is saved when ``starts_at`` / ``ends_at`` passes, so no signal
    fires; this beat task is what notices.
    """

    product_ids = offer_sync.refresh_window_changes()
    logger.info("Offer window sweep: %s products", len(product_ids))
    return {"products": len(product_ids)}
