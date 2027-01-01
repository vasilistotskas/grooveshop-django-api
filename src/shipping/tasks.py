"""Celery tasks of the shipping app."""

from __future__ import annotations

from core import celery_app
from core.cache.invalidation import mark_model_stale
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from shipping.models import ShippingProvider
from shipping.parcel_reports import catch_up_with_the_parcel


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
)
def purge_carrier_gate_surfaces() -> None:
    """Purge what renders where the store's carriers deliver.

    Queued by ``tenant.signals`` when a carrier credential on ``Tenant``
    really changes (``tenant.credentials.CARRIER_CREDENTIAL_FIELDS``);
    runs in that store's schema. The credentials are part of a carrier's
    checkout gate (``shipping.zones.carrier_offers``), like the
    ``ShippingProvider`` row's switch, so the surfaces that declare that
    row are the ones made stale.
    """

    mark_model_stale(ShippingProvider)


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def catch_up_order_with_its_parcel(order_id: int) -> None:
    """:func:`shipping.parcel_reports.catch_up_with_the_parcel`, queued when
    an order's number is written. After that save's commit, so a status it
    wrote is not written over. Safe to run again."""

    catch_up_with_the_parcel(order_id)
