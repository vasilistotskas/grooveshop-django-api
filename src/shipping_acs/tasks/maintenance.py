"""ACS upkeep tasks: station sync, the daily pickup list and the retention purges."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from core.retention import delete_in_batches
from shipping.models import ShippingRate
from shipping_acs.client import TRACKING_ALIASES
from shipping_acs.enum.shipment_state import TERMINAL_STATES
from shipping_acs.exceptions import (
    AcsRetryableError,
    AcsUnprintedVouchersError,
)
from shipping_acs.models import AcsApiCall, AcsTrackingEvent
from shipping_acs.models.api_call import AcsApiCallOutcome
from shipping_acs.services.pickup_lists import AcsPickupLists
from shipping_acs.services.stations import AcsStations
from shipping_acs.services.unrecognised import AcsUnrecognisedVouchers
from shipping_acs.tasks import cod, common
from tenant.celery import TenantTask

logger = logging.getLogger(__name__)


@shared_task(
    name="shipping_acs.tasks.sync_acs_stations",
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    # ACS has been unreachable for half an hour at this time of night.
    # Jitter could shorten all three waits and exhaust them mid-outage.
    retry_backoff=6 * 60,
    retry_jitter=False,
    retry_backoff_max=3600,
    max_retries=3,
)
def sync_acs_stations(self) -> dict[str, int]:
    """Refresh the local AcsStation cache (Phase 2).

    Syncs every country that has an active ACS ``ShippingRate`` —
    there is no longer a single configured "the" ACS country. A store
    with no active ACS rate anywhere has nothing to sync.
    """
    if common.skip_if_acs_unconfigured("sync_acs_stations"):
        return {"upserted": 0, "deactivated": 0}

    # ``.order_by()`` clears ``ShippingRate.Meta.ordering`` — without
    # it, Postgres' ``SELECT DISTINCT`` must include every ``ORDER BY``
    # column, so a country with rates under two different kinds would
    # count as two "distinct" rows and get synced (and counted) twice.
    countries = list(
        ShippingRate.objects.filter(provider__code="acs", is_active=True)
        .order_by()
        .values_list("zone__country_id", flat=True)
        .distinct()
    )
    totals = {"upserted": 0, "deactivated": 0}
    for country in countries:
        result = AcsStations.sync_stations(country=country)
        for key in totals:
            totals[key] += result.get(key, 0)
    logger.info("ACS station sync complete: %s", totals, extra=totals)
    return totals


@shared_task(
    name="shipping_acs.tasks.issue_daily_acs_pickup_list",
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=3,
)
def issue_daily_acs_pickup_list(self) -> dict[str, Any]:
    """Issue the day's pickup list via ACS_Issue_Pickup_List."""
    if common.skip_if_acs_unconfigured("issue_daily_acs_pickup_list"):
        return {"status": "skipped_unconfigured"}

    try:
        pickup_list = AcsPickupLists.issue_daily_pickup_list()
    except AcsUnprintedVouchersError as exc:
        # ACS refused the day over unprinted labels. That is the normal
        # state of the merchant's routine, not an incident: labels are
        # printed the next morning and ACS collects a printed parcel the
        # same day with or without a manifest (webside, 2026-09-21 to
        # 10-10: 43 of 45 parcels collected with no pickup list). So a
        # status and an order note, never an email or a failed task.
        # Every other refusal is an ``AcsAPIError`` and still
        # propagates to Celery as a failure.
        named = (exc.raw or {}).get("Unprinted_Vouchers")
        rows = cod.unprinted_rows(named)
        cod.note_unprinted_on_orders(rows, acs_message=exc.error_message)
        return {
            "status": "blocked_unprinted",
            "unprinted": [row["voucher_no"] for row in rows],
            "order_ids": [row["order_id"] for row in rows],
            # Named by ACS, matching no shipment: recorded and raised to
            # staff by the service (``AcsUnrecognisedVoucher``).
            "unrecognised": AcsUnrecognisedVouchers.vouchers_matching_no_shipment(
                named or []
            ),
            "acs_message": exc.error_message,
        }

    if pickup_list is None:
        logger.info("issue_daily_acs_pickup_list: nothing to issue")
        return {"status": "noop"}

    logger.info(
        "ACS pickup list issued: pickup_list_no=%s voucher_count=%s",
        pickup_list.pickup_list_no,
        pickup_list.voucher_count,
    )
    return {
        "status": "ok",
        "pickup_list_no": pickup_list.pickup_list_no,
        "voucher_count": pickup_list.voucher_count,
    }


@shared_task(
    name="shipping_acs.tasks.purge_expired_acs_api_calls", base=TenantTask
)
def purge_expired_acs_api_calls() -> dict[str, int]:
    """Delete ``AcsApiCall`` rows past their retention period.

    A successful tracking read (the 15-minute poll) is kept
    ``ACS_API_CALL_POLL_RETENTION_DAYS``; every other call, and a failed
    poll, ``ACS_API_CALL_RETENTION_DAYS``.

    Runs per tenant through ``tenant.tasks.fanout_purge_expired_acs_api_calls``;
    the history holds recipient details, so it is not kept indefinitely.
    """

    now = timezone.now()
    polls = delete_in_batches(
        AcsApiCall.objects.filter(
            alias__in=TRACKING_ALIASES,
            outcome=AcsApiCallOutcome.OK,
            created_at__lt=now
            - timedelta(days=settings.ACS_API_CALL_POLL_RETENTION_DAYS),
        )
    )
    others = delete_in_batches(
        AcsApiCall.objects.filter(
            created_at__lt=now
            - timedelta(days=settings.ACS_API_CALL_RETENTION_DAYS)
        )
    )
    deleted = polls + others
    if deleted:
        logger.info(
            "Purged %s ACS API call rows (%s successful tracking reads)",
            deleted,
            polls,
        )
    return {"deleted": deleted, "polls": polls}


@shared_task(
    name="shipping_acs.tasks.purge_expired_acs_tracking_events", base=TenantTask
)
def purge_expired_acs_tracking_events() -> dict[str, int]:
    """Delete checkpoints of settled shipments older than the retention period.

    Only events of a shipment in a terminal state go: the poll and the
    stale-shipment alert still read the history of one in flight.
    ``CARRIER_TRACKING_EVENT_RETENTION_DAYS`` counts from the day the
    event was recorded.
    """

    cutoff = timezone.now() - timedelta(
        days=settings.CARRIER_TRACKING_EVENT_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        AcsTrackingEvent.objects.filter(
            shipment__shipment_state__in=TERMINAL_STATES,
            created_at__lt=cutoff,
        )
    )
    if deleted:
        logger.info(
            "Purged %s ACS tracking events of settled shipments", deleted
        )
    return {"deleted": deleted}
