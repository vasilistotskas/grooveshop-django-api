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

    Re-records their consumer prices, then reindexes them. Queued by
    ``promotion.offer_sync.queue_refresh`` a few seconds after the first
    change, so every change made meanwhile rides along.
    """

    claimed = offer_sync.claim_pending()
    product_ids = claimed.product_ids()
    documents = offer_sync.refresh_products(product_ids)
    if claimed.whole_catalogue():
        offer_sync.refresh_catalogue()
    offer_sync.settle_marks(claimed)
    logger.info(
        "Offer reindex: %s products, %s documents",
        len(product_ids),
        documents,
    )
    return {"products": len(product_ids), "documents": documents}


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
