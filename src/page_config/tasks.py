"""Celery tasks of the page_config app."""

from __future__ import annotations

from core import celery_app
from core.cache.invalidation import mark_model_stale
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from page_config.models import ContentPage


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
)
def purge_legal_disclosures() -> None:
    """Purge the content pages, whose legal texts state what the store has
    switched on (``page_config.legal_disclosures``).

    Queued by ``page_config.signals`` when a ``Tenant`` field one of them
    reads really changes; runs in that store's schema, which the shared
    ``Tenant`` row's save does not.
    """

    mark_model_stale(ContentPage)
