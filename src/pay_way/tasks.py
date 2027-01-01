"""Celery tasks of the pay_way app."""

from __future__ import annotations

from core import celery_app
from core.cache.invalidation import mark_model_stale
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from pay_way.models import PayWay


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
)
def purge_payment_gate_surfaces() -> None:
    """Purge what lists the store's ways to pay.

    Queued by ``tenant.signals`` when a payment credential on ``Tenant``
    really changes (``tenant.credentials.PAYMENT_CREDENTIAL_FIELDS``); runs in
    that store's schema. The credentials decide whether a way through that
    provider is offered (``PayWayService.shopper_facing``), so the surfaces
    that declare the ``PayWay`` row are the ones made stale, the shipping
    ones by cascade.
    """

    mark_model_stale(PayWay)
