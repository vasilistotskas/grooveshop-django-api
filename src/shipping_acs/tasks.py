"""Celery tasks for the ACS shipping integration.

Schedule (registered in ``settings.CELERY_BEAT_SCHEDULE``):

* ``sync-acs-stations`` — daily 03:00 Europe/Athens (Phase 2 only).
* ``issue-acs-pickup-list`` — Mon–Fri 16:30 Europe/Athens.
* ``poll-acs-tracking`` — every 15 minutes.
* ``issue-held-acs-vouchers`` — every 5 minutes.
* ``reconcile-acs-cod-payouts`` — daily 02:30 Europe/Athens.
* ``alert-unremitted-acs-cod`` — daily 03:00 Europe/Athens, after the
  reconcile so an overnight payout is already recorded.

Idempotency:
* ``create_acs_voucher_for_order`` — service method returns the
  existing shipment when ``voucher_no`` is already set.
* ``poll_acs_tracking_one`` — ``AcsTrackingEvent.event_fingerprint``
  unique constraint dedupes events.
* ``issue_daily_acs_pickup_list`` — service method returns ``None``
  when no candidate vouchers exist.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.retention import delete_in_batches
from core.retry import MAIL_TRANSIENT_ERRORS
from emails.send import send_email, was_sent
from order.storefront_links import account_order_path
from shipping.exceptions import (
    ShipmentAwaitingPaymentError,
    ShipmentNotNeededError,
)
from shipping_acs import poll_schedule, voucher_hold
from shipping_acs.attention import voucher_requests_held
from shipping_acs.client import TRACKING_ALIASES
from shipping_acs.emails import StaleShipments, UnremittedCod
from shipping_acs.enum.shipment_state import TERMINAL_STATES
from shipping_acs.exceptions import (
    AcsAPIError,
    AcsConfigError,
    AcsRetryableError,
    AcsUndocumentedHttpError,
    AcsUnprintedVouchersError,
    AcsVoucherRequestHeldError,
    AcsVoucherRequestUnknownError,
)
from shipping_acs.models import AcsShipment
from shipping_acs.services import AcsService
from tenant.celery import TenantTask, run_for_all_tenants

logger = logging.getLogger(__name__)


def _skip_if_acs_unconfigured(task_name: str) -> bool:
    """Return True (and log) when ACS has no credentials for this tenant.

    Fanout tasks (``run_for_all_tenants``) dispatch to every active
    tenant regardless of which carriers they've actually configured —
    an unconfigured tenant must be skipped cleanly here rather than
    letting ``AcsClient.__init__`` blow up with ``AcsConfigError``
    partway through the task.
    """
    from django.db import connection

    from shipping_acs import config as acs_config

    if acs_config.is_configured():
        return False
    logger.info(
        "%s: ACS not configured for tenant=%s — skipping",
        task_name,
        getattr(connection, "schema_name", "public"),
    )
    return True


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError, ConnectionError),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
)
def create_acs_voucher_for_order(self, order_id: int) -> dict[str, Any]:
    """Issue an ACS voucher for ``order_id``."""
    from order.models.order import Order
    from shipping_acs.services import AcsService

    try:
        order = Order.objects.get(id=order_id)
    except Order.DoesNotExist as exc:
        # Defensive retry: the dispatcher already wraps with
        # ``transaction.on_commit``, but a stale-replica read or a
        # connection pool serving an in-flight transaction can still
        # surface DoesNotExist briefly. Without this, prod order 47
        # was permanently marooned in voucher=pending. Cap retries at
        # 3 (~30s total with backoff) so a genuinely-missing order
        # doesn't loop forever.
        if self.request.retries < 3:
            logger.warning(
                "Order %s not yet visible — retrying ACS voucher creation "
                "(attempt %s/3)",
                order_id,
                self.request.retries + 1,
            )
            raise self.retry(exc=exc, countdown=5 * (self.request.retries + 1))
        logger.error("Order %s not found for ACS voucher creation", order_id)
        return {"status": "order_not_found", "order_id": order_id}

    try:
        shipment = AcsService.create_voucher_for_order(order)
    except ShipmentAwaitingPaymentError as exc:
        # Not a failure: the payment webhook dispatches this task again
        # once the shopper pays. No retry, no "creation failed" alert.
        logger.warning(
            "ACS voucher not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {"status": "awaiting_payment", "order_id": order_id}
    except ShipmentNotNeededError as exc:
        # Not a failure: the order was canceled or refunded while the
        # request waited (a retry's backoff, a held request). Nothing is
        # to ship, so no retry and no "creation failed" alert.
        logger.warning(
            "ACS voucher not created for order %s: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {"status": "not_needed", "order_id": order_id}
    except AcsConfigError as exc:
        # The tenant has no ACS credentials. AcsConfigError is a SIBLING
        # of AcsAPIError, not a subclass, so it matched neither the
        # retry policy nor the alert branch below and the task simply
        # died: the customer has a confirmed order with stock already
        # decremented, no parcel, and nothing anywhere says so.
        # check_stale_acs_shipments cannot surface it either — it keys
        # off shipments that already have tracking events.
        #
        # Retrying is pointless (credentials do not appear on their own),
        # so alert loudly and stop. This is the failure mode a tenant
        # hits when payment credentials were backfilled but carrier ones
        # were not.
        from shipping.alerts import alert_admins_shipment_creation_failed

        logger.error(
            "ACS not configured for this tenant — order %s has no "
            "voucher and no retry is possible: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="ACS",
            error=f"ACS credentials missing for this tenant: {exc}",
            remedy=(
                "Add the store's ACS credentials, then press “Issue ACS "
                "voucher now” on the order's ACS shipment."
            ),
        )
        return {
            "status": "acs_not_configured",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsVoucherRequestUnknownError as exc:
        # The request may have reached ACS and its answer was lost, now
        # or earlier: ACS may hold a voucher. The service alerted staff
        # when the state began; nothing here may send another request.
        logger.warning(
            "ACS voucher request for order %s has an unknown outcome: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {
            "status": "voucher_request_unknown",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsVoucherRequestHeldError as exc:
        # Not sent: ACS is failing and the store's voucher requests
        # wait (``shipping_acs.voucher_hold``). No retry from here: a
        # hold outlasts this task's retries, and
        # ``issue_held_acs_vouchers`` sends the order once ACS answers.
        logger.info(
            "ACS voucher request for order %s is held: %s",
            order_id,
            exc,
            extra={"order_id": order_id},
        )
        return {
            "status": "voucher_request_held",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsRetryableError:
        # Never reached ACS (a connection never made, the request cap,
        # 403 / 406). Re-raise so Celery's autoretry_for handles it —
        # AcsRetryableError subclasses AcsAPIError, so the broader
        # handler below would otherwise swallow it as a permanent
        # business error. A lost answer never gets here: the service
        # turns it into AcsVoucherRequestUnknownError.
        raise
    except AcsUndocumentedHttpError as exc:
        # An HTTP 4xx that is not ACS's own answer (a proxy's, a
        # gateway's): no voucher was made, and nothing was said about
        # the order. While a hold is in force the service left a held
        # order held, and ``issue_held_acs_vouchers`` sends it again.
        if voucher_requests_held().filter(order_id=order_id).exists():
            logger.warning(
                "ACS voucher request for order %s was answered by "
                "something that is not ACS; it stays held: %s",
                order_id,
                exc,
                extra={"order_id": order_id, "http_status": exc.http_status},
            )
            return {
                "status": "voucher_request_held",
                "order_id": order_id,
                "message": str(exc),
            }
        # Nothing sends any other order again by itself (one that was
        # not held, or was held with no hold in force any more), so
        # staff are told, and not to fix an address that nobody refused.
        from shipping.alerts import alert_admins_shipment_creation_failed

        logger.error(
            "ACS voucher request for order %s was answered by something "
            "that is not ACS: %s",
            order_id,
            exc,
            extra={"order_id": order_id, "http_status": exc.http_status},
        )
        alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="ACS",
            error=str(exc),
            remedy=(
                "The answer did not come from ACS itself, so ACS refused "
                "nothing about the order. Press “Issue ACS voucher now” on "
                "the order's ACS shipment to send the request again."
            ),
        )
        return {
            "status": "acs_api_error",
            "order_id": order_id,
            "message": str(exc),
        }
    except AcsAPIError as exc:
        # Business error (bad address, unacceptable destination
        # station, …) — permanent, no retry. Tell a human immediately:
        # the customer has checked out and is waiting (prod order 143
        # stranded invisibly for 10 days on exactly this path).
        from shipping.alerts import alert_admins_shipment_creation_failed

        logger.error(
            "ACS business error for order %s: %s",
            order_id,
            exc,
            extra={
                "order_id": order_id,
                "alias": exc.alias,
                "http_status": exc.http_status,
            },
        )
        alert_admins_shipment_creation_failed(
            order_id=order_id,
            carrier="ACS",
            error=str(exc),
            remedy=(
                "Fix the address on the order, then press “Issue ACS "
                "voucher now” on the order's ACS shipment."
            ),
        )
        return {
            "status": "acs_api_error",
            "order_id": order_id,
            "message": str(exc),
        }

    logger.info(
        "ACS voucher created for order %s: voucher_no=%s",
        order_id,
        shipment.voucher_no,
        extra={"order_id": order_id, "voucher_no": shipment.voucher_no},
    )
    return {
        "status": "ok",
        "order_id": order_id,
        "voucher_no": shipment.voucher_no,
    }


@shared_task(base=TenantTask)
def issue_held_acs_vouchers(*, max_per_run: int = 80) -> dict[str, Any]:
    """Send the voucher requests that waited while ACS was failing.

    The only retry of a held request: ``create_acs_voucher_for_order``
    ends as ``voucher_request_held`` without using its own retries, which
    a real outage outlasts. Three cases, by the store's voucher hold
    (``shipping_acs.voucher_hold``):

    * **closed**: once ``AcsVoucherHold.retry_after`` has passed, ask ACS
      one read. No answer, nothing else is sent. An answer allows one
      request first.
    * **one request first**: dispatch one held request, unless one is
      already in flight. Its voucher ends the hold; a lost answer closes
      it again and doubles the wait.
    * **no hold**: dispatch every held request, at most ``max_per_run`` a
      run and spaced like the tracking polls
      (``ACS_POLL_DISPATCH_SPACING_SECONDS``: 80 take 280 s at the
      defaults, inside the 5-minute tick), so they do not queue for a
      request slot and exhaust their retries on it.

    **Which request goes first**: the one this sweep tried longest ago,
    never tried before all others, then the one held longest. The sweep
    records its choice (``voucher_request_retried_at``) before it
    dispatches, so whatever becomes of that request, even one that never
    runs or is refused before its claim on every attempt, the next tick
    chooses another and no order keeps the rest waiting behind it.

    No retry policy: the next tick is the retry.
    """
    if _skip_if_acs_unconfigured("issue_held_acs_vouchers"):
        return {"status": "skipped_unconfigured"}

    hold = voucher_hold.in_force()
    if hold is not None and hold.trial_allowed_at is None:
        if (
            timezone.now() < hold.retry_after
            or not AcsService.acs_answers_a_read()
        ):
            return {"status": "held", "dispatched": 0}
        voucher_hold.allow_trial()
        hold = voucher_hold.in_force()

    if hold is None:
        status, limit = "open", max_per_run
    elif hold.holds(timezone.now()):
        # Closed again meanwhile, or the one request is in flight.
        return {"status": "one_request_first", "dispatched": 0}
    else:
        status, limit = "one_request_first", 1

    chosen = list(
        voucher_requests_held()
        .order_by(
            F("voucher_request_retried_at").asc(nulls_first=True),
            "voucher_request_held_at",
            "pk",
        )
        .values_list("pk", "order_id")[:limit]
    )
    AcsShipment.objects.filter(pk__in=[pk for pk, _order_id in chosen]).update(
        voucher_request_retried_at=timezone.now()
    )
    order_ids = [order_id for _pk, order_id in chosen]
    spacing = settings.ACS_POLL_DISPATCH_SPACING_SECONDS
    for index, order_id in enumerate(order_ids):
        create_acs_voucher_for_order.apply_async(
            args=[order_id], countdown=index * spacing
        )
    if order_ids:
        logger.info(
            "issue_held_acs_vouchers: %s held voucher request(s) dispatched "
            "(%s)",
            len(order_ids),
            status,
        )
    return {"status": status, "dispatched": len(order_ids)}


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=3600,
    max_retries=3,
)
def sync_acs_stations(self) -> dict[str, int]:
    """Refresh the local AcsStation cache (Phase 2).

    Syncs every country that has an active ACS ``ShippingRate`` —
    there is no longer a single configured "the" ACS country. A store
    with no active ACS rate anywhere has nothing to sync.
    """
    if _skip_if_acs_unconfigured("sync_acs_stations"):
        return {"upserted": 0, "deactivated": 0}

    from shipping.models import ShippingRate
    from shipping_acs.services import AcsService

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
        result = AcsService.sync_stations(country=country)
        for key in totals:
            totals[key] += result.get(key, 0)
    logger.info("ACS station sync complete: %s", totals, extra=totals)
    return totals


def _unprinted_rows(voucher_numbers: list[str] | None = None) -> list[dict]:
    """Order/voucher pairs for vouchers still awaiting a printed label.

    ``voucher_numbers`` scopes the lookup to the vouchers ACS itself
    named in a rejection; without it the local ``label_printed_at``
    mirror decides. ACS is authoritative, so its list wins when present.
    """
    from shipping_acs.enum.shipment_state import AcsShipmentState
    from shipping_acs.models import AcsShipment

    queryset = AcsShipment.objects.real().filter(
        voucher_no__isnull=False,
        pickup_list__isnull=True,
        shipment_state=AcsShipmentState.NEW,
    )
    if voucher_numbers:
        queryset = queryset.filter(voucher_no__in=voucher_numbers)
    else:
        queryset = queryset.filter(label_printed_at__isnull=True)

    return [
        {"voucher_no": s.voucher_no, "order_id": s.order_id}
        for s in queryset.order_by("order_id")
    ]


def _note_unprinted_on_orders(rows: list[dict], *, acs_message: str) -> None:
    """Record the pickup-list block on each order it holds back.

    The order page is where staff look when a customer asks why their
    parcel has not moved. Nobody is emailed: ACS collects a printed
    parcel whether or not a manifest was issued, so a refused list is
    bookkeeping, not an incident.
    """
    from order.models.history import OrderHistory
    from order.models.order import Order

    orders = Order.objects.in_bulk([row["order_id"] for row in rows])
    for row in rows:
        order = orders.get(row["order_id"])
        if order is None:
            continue
        OrderHistory.log_note(
            order=order,
            note=(
                f"ACS refused today's pickup list: voucher "
                f"{row['voucher_no']} has no printed label"
                + (f" (ACS: {acs_message})" if acs_message else "")
                + ". Print its label (ACS shipments → Print labels for "
                "selected shipments), then press Issue ACS pickup list now."
            ),
        )


def _unremitted_cod_rows(older_than_days: int) -> list[dict]:
    """COD parcels ACS delivered but never remitted the cash for, as the
    rows the alert lists. The rule is
    :func:`shipping_acs.attention.unremitted_cod_shipments`, shared with
    the dashboard counter."""
    from shipping_acs.attention import unremitted_cod_shipments

    return [
        {
            "order_id": shipment.order_id,
            "voucher_no": shipment.voucher_no,
            "cod_amount": str(shipment.cod_amount),
            "delivered_on": shipment.delivery_date.date().isoformat(),
            "days_since_delivery": (
                timezone.now() - shipment.delivery_date
            ).days,
            "order_status": getattr(shipment.order, "status", None),
            "payment_status": getattr(shipment.order, "payment_status", None),
        }
        for shipment in unremitted_cod_shipments(older_than_days)
        .select_related("order")
        .order_by("delivery_date")
    ]


@shared_task(bind=True, base=TenantTask)
def alert_unremitted_cod_payouts(self) -> dict[str, Any]:
    """Report COD money ACS delivered against but never paid out.

    The measured ACS remittance lag is ~4 days (vouchers 9803465770 and
    9803475172, both delivered 2026-09-03 and remitted 2026-09-07), so
    the default threshold leaves headroom and fires only on genuinely
    overdue money rather than on the normal wait.
    """
    if _skip_if_acs_unconfigured("alert_unremitted_cod_payouts"):
        return {"status": "skipped_unconfigured"}

    from shipping_acs.attention import cod_remittance_days

    older_than_days = cod_remittance_days()
    rows = _unremitted_cod_rows(older_than_days)
    if not rows:
        logger.info(
            "alert_unremitted_cod_payouts: every COD parcel delivered more "
            "than %s day(s) ago has been remitted",
            older_than_days,
        )
        return {"status": "ok", "unremitted": 0}

    # One structured line naming every parcel: the whole point is that
    # "ACS owes you money" is only actionable with the voucher numbers.
    logger.warning(
        "alert_unremitted_cod_payouts: %s COD parcel(s) delivered over %s "
        "day(s) ago with no ACS payout — %s",
        len(rows),
        older_than_days,
        rows,
    )

    try:
        sent = was_sent(
            send_email(
                "ops.unremitted_cod",
                UnremittedCod(rows=rows, older_than_days=older_than_days),
            )
        )
    except Exception as exc:
        logger.error(
            "alert_unremitted_cod_payouts: failed to send the alert for %s "
            "parcel(s): %s",
            len(rows),
            exc,
        )
        return {"status": "ok", "unremitted": len(rows), "alerted": 0}

    return {
        "status": "ok",
        "unremitted": len(rows),
        "alerted": len(rows) if sent else 0,
    }


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=3,
)
def issue_daily_acs_pickup_list(self) -> dict[str, Any]:
    """Issue the day's pickup list via ACS_Issue_Pickup_List."""
    if _skip_if_acs_unconfigured("issue_daily_acs_pickup_list"):
        return {"status": "skipped_unconfigured"}

    from shipping_acs.services import AcsService

    try:
        pickup_list = AcsService.issue_daily_pickup_list()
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
        rows = _unprinted_rows(named)
        _note_unprinted_on_orders(rows, acs_message=exc.error_message)
        return {
            "status": "blocked_unprinted",
            "unprinted": [row["voucher_no"] for row in rows],
            "order_ids": [row["order_id"] for row in rows],
            # Named by ACS, matching no shipment: recorded and raised to
            # staff by the service (``AcsUnrecognisedVoucher``).
            "unrecognised": AcsService.vouchers_matching_no_shipment(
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


# Distributed mutex key + TTL for the polling-batch dispatcher.
# TTL is shorter than the 15-minute beat tick so a crashed worker
# can't permanently block the next run — autoexpiry releases the
# lock after 13 minutes if our ``finally`` block didn't fire.
_POLL_BATCH_LOCK_KEY = "acs:poll_batch:lock"
_POLL_BATCH_LOCK_TTL = 13 * 60  # 13 minutes


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def poll_acs_tracking_batch(self) -> dict[str, int]:
    """Dispatch per-shipment poll tasks for the non-terminal shipments due.

    A shipment is due when its ``next_poll_at`` falls before the next
    run (``shipping_acs.poll_schedule``); never polled is due first.

    The number of calls in flight is bounded where they are made, by the
    per-account slots in ``shipping_acs.concurrency``, not here. The
    dispatch spacing (``ACS_POLL_DISPATCH_SPACING_SECONDS``) only paces
    the fan-out to what those slots can serve, so the polls do not all
    queue for a slot at once and exhaust their wait, and a run dispatches
    no more than fit before the next run (``batch_capacity``). Each poll
    expires at the next run: one not started by then is dispatched again
    by that run instead of beside it. A shipment left over waits for the
    next run, logged.

    Concurrency-safe via a Redis-backed ``cache.add`` mutex: with
    ``celery-beat`` enqueuing into a shared RabbitMQ queue and the
    HPA running multiple worker pods, two consumers could otherwise
    each dequeue this beat task and each dispatch the full 200-task
    fan-out, doubling the load on the slots. The mutex makes the batch
    single-flight cluster-wide.
    """
    if _skip_if_acs_unconfigured("poll_acs_tracking_batch"):
        return {"dispatched": 0, "skipped": True}

    from django.core.cache import cache
    from django.db.models import Q

    from shipping_acs.enum.shipment_state import AcsShipmentState
    from shipping_acs.models import AcsShipment
    from shipping_acs.services import TERMINAL_ORDER_STATUSES

    # ``cache.add`` is atomic on Redis (SET NX with TTL) — only one
    # worker per cluster wins the lock per beat tick.
    if not cache.add(_POLL_BATCH_LOCK_KEY, 1, _POLL_BATCH_LOCK_TTL):
        logger.info(
            "poll_acs_tracking_batch: another worker holds the lock — "
            "skipping this tick."
        )
        return {"dispatched": 0, "skipped": True}

    try:
        interval = poll_schedule.poll_interval()
        capacity = poll_schedule.batch_capacity()
        due_before = timezone.now() + interval
        candidates = list(
            AcsShipment.objects.real()
            .filter(voucher_no__isnull=False)
            .exclude(
                Q(
                    shipment_state__in=[
                        AcsShipmentState.PENDING_CREATION,
                        AcsShipmentState.DELIVERED,
                        AcsShipmentState.RETURNED,
                        AcsShipmentState.CANCELED,
                        AcsShipmentState.LOST,
                    ]
                )
                # A finished order has nothing left to track; a shipment
                # that never progressed past NEW would otherwise be
                # polled forever (prod order 56, COMPLETED since May).
                | Q(order__status__in=TERMINAL_ORDER_STATUSES)
            )
            .filter(
                Q(next_poll_at__isnull=True) | Q(next_poll_at__lt=due_before)
            )
            .order_by(F("next_poll_at").asc(nulls_first=True), "pk")
            .values_list("id", flat=True)[: capacity + 1]
        )
        if len(candidates) > capacity:
            logger.warning(
                "poll_acs_tracking_batch: more shipments due than the %s "
                "one run can poll; the rest wait for the next run.",
                capacity,
            )
            candidates = candidates[:capacity]

        spacing = settings.ACS_POLL_DISPATCH_SPACING_SECONDS
        expires = interval.total_seconds()
        for index, shipment_id in enumerate(candidates):
            poll_acs_tracking_one.apply_async(
                args=[shipment_id],
                countdown=index * spacing,
                expires=expires,
            )
        return {"dispatched": len(candidates)}
    finally:
        cache.delete(_POLL_BATCH_LOCK_KEY)


@shared_task(base=TenantTask)
def poll_acs_tracking_one(shipment_id: int) -> dict[str, Any]:
    """Poll a single AcsShipment's tracking details.

    Never retried: a poll that finds no free slot or cannot reach ACS
    leaves ``next_poll_at`` as it was, so the next run polls the
    shipment again. A Celery retry would only add to the next run's
    polls and queue for the same slots.
    """
    from shipping_acs.models import AcsShipment
    from shipping_acs.services import AcsService

    try:
        shipment = AcsShipment.objects.select_related("order").get(
            id=shipment_id
        )
    except AcsShipment.DoesNotExist:
        return {"status": "not_found", "shipment_id": shipment_id}

    try:
        shipment = AcsService.poll_shipment_tracking(shipment)
    except (AcsRetryableError, ConnectionError) as exc:
        # Before AcsAPIError, which AcsRetryableError subclasses.
        logger.warning(
            "ACS tracking poll deferred to the next run for shipment=%s: %s",
            shipment_id,
            exc,
        )
        return {"status": "deferred", "shipment_id": shipment_id}
    except AcsAPIError as exc:
        logger.warning(
            "ACS tracking poll failed for shipment=%s: %s",
            shipment_id,
            exc,
        )
        return {
            "status": "acs_api_error",
            "shipment_id": shipment_id,
            "message": str(exc),
        }

    return {
        "status": "ok",
        "shipment_id": shipment_id,
        "shipment_state": shipment.shipment_state,
    }


@shared_task(base=TenantTask)
def purge_expired_acs_api_calls() -> dict[str, int]:
    """Delete ``AcsApiCall`` rows past their retention period.

    A successful tracking read (the 15-minute poll) is kept
    ``ACS_API_CALL_POLL_RETENTION_DAYS``; every other call, and a failed
    poll, ``ACS_API_CALL_RETENTION_DAYS``.

    Runs per tenant through ``tenant.tasks.fanout_purge_expired_acs_api_calls``;
    the history holds recipient details, so it is not kept indefinitely.
    """
    from shipping_acs.models import AcsApiCall
    from shipping_acs.models.api_call import AcsApiCallOutcome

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


@shared_task(base=TenantTask)
def purge_expired_acs_tracking_events() -> dict[str, int]:
    """Delete checkpoints of settled shipments older than the retention period.

    Only events of a shipment in a terminal state go: the poll and the
    stale-shipment alert still read the history of one in flight.
    ``CARRIER_TRACKING_EVENT_RETENTION_DAYS`` counts from the day the
    event was recorded.
    """
    from shipping_acs.models import AcsTrackingEvent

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


@shared_task(bind=True, base=TenantTask)
def check_stale_acs_shipments(self) -> dict[str, Any]:
    """Alert admins about non-terminal shipments with no tracking movement.

    Two staleness classes are reported (real prod cases, 2026-07-11):

    * **Stale tracking** — voucher exists, state non-terminal, and no
      tracking event for ``settings.ACS_STALE_SHIPMENT_DAYS`` days
      (falling back to ``created_at`` when no event was ever
      recorded). Caught: a parcel stuck at the destination station
      after a wrong-address delivery failure; a voucher sitting in
      ``new`` for 50 days because the parcel was never handed over.
    * **Stranded mint** — ``pending_creation`` for over 24 hours.
      Voucher creation normally completes in seconds; a day-old
      pending row means the mint task failed permanently or was lost
      (order 143 stranded 10 days). The immediate mint-failure alert
      (``shipping.alerts``) is the fast path; this digest is the
      backstop for failures where no exception handler ran.

    Mirrors ``product.tasks.check_low_stock_products``: rows are
    claimed atomically (``stale_alert_sent=True``) before the email so
    concurrent runs can't double-send, and the claim is released when
    the email cannot be sent. The flag is re-armed by
    ``AcsService.poll_shipment_tracking`` when a new event arrives, so
    a shipment that moves and stalls again alerts afresh.

    Alerted shipments keep polling — the alert asks a human to either
    chase the parcel with ACS or retire the row via the admin action
    ("Retire selected shipments"), which sets a terminal state and
    thereby stops the poller.

    The classes are :func:`shipping_acs.attention.stale_shipment_q`, which
    the dashboard counter reads too. A store that switched off
    ``ops.stale_shipments`` gets no email and keeps no claim, and keeps
    the count.
    """
    from shipping_acs.attention import stale_shipment_q, stale_threshold_days
    from shipping_acs.models import AcsShipment

    threshold_days = stale_threshold_days()
    now = timezone.now()

    with transaction.atomic():
        shipment_ids = list(
            # ``of=("self",)``: lock only the shipment rows — the order /
            # pay-way join in the rule sits on the nullable side of an
            # outer join, which PostgreSQL refuses to lock FOR UPDATE.
            AcsShipment.objects.real()
            .select_for_update(skip_locked=True, of=("self",))
            .filter(stale_alert_sent=False)
            .filter(stale_shipment_q(now, threshold_days))
            .values_list("id", flat=True)
        )
        if not shipment_ids:
            return {"alerted": 0}
        AcsShipment.objects.filter(id__in=shipment_ids).update(
            stale_alert_sent=True
        )

    shipments = list(
        AcsShipment.objects.filter(id__in=shipment_ids)
        .select_related("order")
        # Explicit: parcels created in the same instant would otherwise
        # come out of the database in any order, so the digest differed
        # from one run to the next.
        .order_by("-created_at", "id")
    )

    try:
        deliveries = send_email(
            "ops.stale_shipments",
            StaleShipments(
                shipments=shipments, threshold_days=threshold_days, as_of=now
            ),
        )
    except Exception as exc:
        logger.exception(
            "check_stale_acs_shipments: failed to send alert email",
        )
        AcsShipment.objects.filter(id__in=shipment_ids).update(
            stale_alert_sent=False
        )
        return {"alerted": 0, "error": str(exc)}
    if not was_sent(deliveries):
        # Switched off by the store, nobody to write to, or ACS off: release
        # the claim, so the parcels are all in the first digest after the
        # store turns it back on, and the dashboard counts them meanwhile.
        reason = deliveries[0].status
        logger.warning(
            "check_stale_acs_shipments: not sent (%s) — rolling back claim",
            reason,
        )
        AcsShipment.objects.filter(id__in=shipment_ids).update(
            stale_alert_sent=False
        )
        return {"alerted": 0, "reason": reason}

    logger.info(
        "Stale ACS shipment alert sent for %s shipment(s): %s",
        len(shipment_ids),
        shipment_ids,
    )
    return {"alerted": len(shipment_ids), "ids": shipment_ids}


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=(AcsRetryableError,),
    retry_backoff=True,
    retry_backoff_max=3600,
    max_retries=3,
)
def reconcile_acs_cod_payouts(self) -> dict[str, int]:
    """Pull yesterday's COD payouts and upsert AcsCodPayout rows.

    Scheduled daily via Celery beat (``reconcile-acs-cod-payouts``)
    after midnight Athens time so the data set is finalised.
    Idempotent on (voucher_no, cod_payment_date).

    ``cod_payment_date`` defaults to **yesterday** (Athens time) — ACS
    rejects an empty ``COD_Payment_Date`` with ``"Error fill data"`` and
    the beat schedule fires at 02:30 Europe/Athens, by which point
    yesterday's data is finalised on ACS' side.
    """
    if _skip_if_acs_unconfigured("reconcile_acs_cod_payouts"):
        return {"upserted": 0, "linked": 0, "skipped": 0}

    from datetime import timedelta

    from django.utils import timezone

    from shipping_acs.services import AcsService

    yesterday = (timezone.localtime() - timedelta(days=1)).date()
    # silent_for_customer: the payment-flip and DELIVERED → COMPLETED
    # advance are internal bookkeeping — the customer already received
    # the DELIVERED notification days earlier and paid the courier in
    # person, so a "completed" email now adds nothing (site-owner
    # decision 2026-07-11: COD reconcile must never email customers).
    result = AcsService.reconcile_cod_payouts(
        cod_payment_date=yesterday, silent_for_customer=True
    )
    # ``extra=result`` would crash because ``result['created'/'updated']``
    # collide with built-in ``LogRecord`` attributes. Namespace under a
    # wrapper key so the structured fields stay queryable.
    logger.info(
        "ACS COD reconciliation complete: %s",
        result,
        extra={"counters": result},
    )
    return result


@shared_task(
    bind=True,
    base=TenantTask,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=3,
)
def acs_send_arrival_notification(self, shipment_id: int) -> dict[str, Any]:
    """Notify the customer that their parcel is out for delivery.

    Mirrors :func:`shipping_boxnow.tasks.boxnow_send_arrival_notification`
    in shape — emails + in-app notification.  Email templates live at
    ``core/templates/emails/order/acs_out_for_delivery.{html,txt}`` and
    are rendered with the order language; in-app notifications fan out
    through ``notification.services.create_user_notification``.

    Both side-effects are independent: a failure in one does not block
    the other.  On any unexpected exception Celery retries the whole
    task — both calls are idempotent enough for duplicate delivery to
    be acceptable.
    """
    # Heavy imports are deferred so the task module imports cleanly at
    # worker start without pulling in the full ORM graph for
    # shipping_acs, order and notification apps.
    from emails.send import send_email, was_sent
    from notification.enum import (
        NotificationCategoryEnum,
        NotificationKindEnum,
        NotificationPriorityEnum,
        NotificationTypeEnum,
    )
    from notification.services import create_user_notification
    from shipping_acs.models import AcsShipment

    try:
        shipment = AcsShipment.objects.select_related("order").get(
            id=shipment_id
        )
    except AcsShipment.DoesNotExist:
        logger.warning(
            "AcsShipment %s not found — cannot send arrival notification",
            shipment_id,
        )
        return {"status": "not_found", "shipment_id": shipment_id}

    order = shipment.order
    email_sent = was_sent(send_email("shipping.acs_out_for_delivery", shipment))

    if order.user_id:
        translations: dict[str, dict[str, str]] = {
            "el": {
                "title": "Το πακέτο σας είναι καθ' οδόν",
                "message": (
                    f"Voucher: {shipment.voucher_no}. "
                    "Ο μεταφορέας θα επικοινωνήσει σύντομα."
                ),
            },
        }
        # The notification side-effect is best-effort — wrap so a fail
        # there doesn't roll back the email send (already committed).
        try:
            with transaction.atomic():
                create_user_notification(
                    user=order.user,
                    translations=translations,
                    kind=NotificationKindEnum.SUCCESS,
                    category=NotificationCategoryEnum.SHIPPING,
                    priority=NotificationPriorityEnum.HIGH,
                    notification_type=NotificationTypeEnum.ACS_OUT_FOR_DELIVERY,
                    link=account_order_path(order),
                )
        except Exception as exc:
            logger.warning(
                "ACS arrival in-app notification failed for order=%s: %s",
                order.id,
                exc,
            )

    return {
        "status": "sent" if email_sent else "email_not_sent",
        "order_id": order.id,
        "voucher_no": shipment.voucher_no,
    }


# ---------------------------------------------------------------------------
# Fan-outs: beat runs each in the public schema, and it queues the task in
# every store's. Each keeps the name it had in ``tenant.tasks``, by which
# beat, queued messages and deferred dispatches address it.
# ---------------------------------------------------------------------------


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_poll_acs_tracking_batch"
)
def fanout_poll_acs_tracking_batch():
    return run_for_all_tenants("shipping_acs.tasks.poll_acs_tracking_batch")


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_issue_held_acs_vouchers"
)
def fanout_issue_held_acs_vouchers():
    return run_for_all_tenants("shipping_acs.tasks.issue_held_acs_vouchers")


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_reconcile_acs_cod_payouts"
)
def fanout_reconcile_acs_cod_payouts():
    return run_for_all_tenants("shipping_acs.tasks.reconcile_acs_cod_payouts")


@shared_task(base=TenantTask, name="tenant.tasks.fanout_sync_acs_stations")
def fanout_sync_acs_stations():
    return run_for_all_tenants("shipping_acs.tasks.sync_acs_stations")


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_issue_daily_acs_pickup_list"
)
def fanout_issue_daily_acs_pickup_list():
    return run_for_all_tenants("shipping_acs.tasks.issue_daily_acs_pickup_list")


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_alert_unremitted_cod_payouts"
)
def fanout_alert_unremitted_cod_payouts():
    # AcsShipment and AcsCodPayout are tenant-scoped, so beat must
    # dispatch per-schema or the check runs against an empty public one.
    return run_for_all_tenants(
        "shipping_acs.tasks.alert_unremitted_cod_payouts"
    )


# A retention sweep like the ones above: the ACS call history holds
# recipient details, so it reaches SUSPENDED tenants too.
@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_purge_expired_acs_api_calls"
)
def fanout_purge_expired_acs_api_calls():
    return run_for_all_tenants(
        "shipping_acs.tasks.purge_expired_acs_api_calls",
        include_suspended=True,
    )


# More retention sweeps, so they reach SUSPENDED tenants too: a store's
# billing state does not pause a deletion the platform promised.
@shared_task(
    base=TenantTask,
    name="tenant.tasks.fanout_purge_expired_acs_tracking_events",
)
def fanout_purge_expired_acs_tracking_events():
    return run_for_all_tenants(
        "shipping_acs.tasks.purge_expired_acs_tracking_events",
        include_suspended=True,
    )


@shared_task(
    base=TenantTask, name="tenant.tasks.fanout_check_stale_acs_shipments"
)
def fanout_check_stale_acs_shipments():
    return run_for_all_tenants("shipping_acs.tasks.check_stale_acs_shipments")
