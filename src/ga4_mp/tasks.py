"""Celery tasks: the GA4 ``purchase`` of a paid order, and the log's purge.

Why the send is async: the round trip to Google is a request the paying
shopper's webhook has no business waiting on.

Idempotency: ``Ga4MpEventLog`` has one row per order. The task claims it
under an advisory lock on the order, and a row that is not ``PENDING`` ends
the task, so a second ``order_paid``, a redelivered message or the sweep's
copy of a publish (``docs/deferred-dispatch.md``) sends nothing. Google
drops a ``purchase`` whose ``transaction_id`` it already has, which covers
the one case a lock cannot: a send whose answer was lost.

Retry: when no HTTP answer came back (``Ga4MpTransientError``), and on a
transient database error before the send (``TRANSIENT_DB_ERRORS``); a retry
after a send whose save failed sends again, which Google drops by
``transaction_id``. Google says of a non-2xx "Don't retry the same request",
so an answer of any status ends the task: 2xx is ``SENT`` and any other is
``FAILED``.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from celery import shared_task
from django import db
from django.conf import settings
from django.utils import timezone

from core.db.locks import LockWaitRanOut, held_across_calls
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import TRANSIENT_DB_ERRORS
from ga4_mp import client
from ga4_mp.exceptions import (
    Ga4MpRequestError,
    Ga4MpTransientError,
)
from ga4_mp.models import (
    Ga4MpEventLog,
    Ga4MpEventStatus,
    Ga4MpSkipReason,
)
from ga4_mp.services import (
    build_purchase_payload,
    event_log_of,
    ga4_context,
    is_ga4_mp_enabled,
    loggable_payload,
)
from order.checkout.discounts import DiscountSnapshotMismatch
from order.models.order import Order
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)

_MICROS_PER_SECOND = 1_000_000


def _skip(log: Ga4MpEventLog, reason: Ga4MpSkipReason) -> None:
    log.status = Ga4MpEventStatus.SKIPPED
    log.skip_reason = reason
    log.save(update_fields=["status", "skip_reason", "updated_at"])
    logger.info(
        "ga4_mp: purchase of order %s not sent (%s)", log.order_id, reason
    )


def _send_once(
    order: Order, *, purchased_at_micros: int, final_attempt: bool
) -> None:
    log = event_log_of(order)
    if log.status != Ga4MpEventStatus.PENDING:
        logger.info(
            "ga4_mp: purchase of order %s already %s, skipping",
            order.pk,
            log.status,
        )
        return

    context = ga4_context(order)
    if context is None:
        _skip(log, Ga4MpSkipReason.NO_CONTEXT)
        return

    oldest_micros = int(
        (
            timezone.now()
            - timedelta(hours=settings.GA4_MP_MAX_EVENT_AGE_HOURS)
        ).timestamp()
        * _MICROS_PER_SECOND
    )
    if purchased_at_micros < oldest_micros:
        _skip(log, Ga4MpSkipReason.TOO_OLD)
        return

    try:
        payload = build_purchase_payload(
            order, context, purchased_at_micros=purchased_at_micros
        )
    except DiscountSnapshotMismatch as exc:
        log.status = Ga4MpEventStatus.FAILED
        log.error_message = str(exc)
        log.save(update_fields=["status", "error_message", "updated_at"])
        logger.error(
            "ga4_mp: purchase of order %s has unusable figures: %s",
            order.pk,
            exc,
        )
        return
    log.payload = loggable_payload(payload)
    try:
        http_status = client.send(payload)
    except Ga4MpTransientError as exc:
        # The retry finds the row PENDING; the last attempt ends it.
        log.error_message = str(exc)
        if final_attempt:
            log.status = Ga4MpEventStatus.FAILED
        log.save(
            update_fields=["payload", "error_message", "status", "updated_at"]
        )
        raise
    except Ga4MpRequestError as exc:
        log.status = Ga4MpEventStatus.FAILED
        log.error_message = str(exc)
        log.save(
            update_fields=["payload", "error_message", "status", "updated_at"]
        )
        logger.error(
            "ga4_mp: purchase of order %s could not be sent: %s", order.pk, exc
        )
        return

    log.http_status = http_status
    if 200 <= http_status < 300:
        log.status = Ga4MpEventStatus.SENT
        log.error_message = ""
    else:
        log.status = Ga4MpEventStatus.FAILED
        log.error_message = f"Google Analytics answered HTTP {http_status}"
        logger.error(
            "ga4_mp: purchase of order %s refused with HTTP %s",
            order.pk,
            http_status,
        )
    log.save(
        update_fields=[
            "payload",
            "http_status",
            "status",
            "error_message",
            "updated_at",
        ]
    )


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(Ga4MpTransientError, *TRANSIENT_DB_ERRORS),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    ignore_result=True,
)
def dispatch_purchase_event(
    self, order_id: int, purchased_at_micros: int
) -> None:
    """Send the ``purchase`` of ``order_id``, paid at ``purchased_at_micros``
    (Unix time in microseconds, fixed when ``order_paid`` was sent so every
    copy and retry reports the same moment).

    Scheduled on commit by ``ga4_mp.signals``, so the order is visible by
    the time this runs.
    """
    if not is_ga4_mp_enabled():
        logger.info(
            "ga4_mp: off or not configured, purchase of order %s not sent",
            order_id,
        )
        return

    try:
        order = Order.objects.prefetch_related("items", "vat_lines").get(
            pk=order_id
        )
    except Order.DoesNotExist:
        logger.warning(
            "ga4_mp: order %s vanished before its purchase was sent", order_id
        )
        return

    try:
        with held_across_calls(
            f"ga4_mp.order:{db.connection.schema_name}:{order_id}"
        ):
            _send_once(
                order,
                purchased_at_micros=purchased_at_micros,
                final_attempt=self.request.retries >= self.max_retries,
            )
    except LockWaitRanOut as exc:
        # The holder is still waiting on Google; the next attempt finds its
        # row done.
        raise Ga4MpTransientError(
            f"The purchase of order {order_id} is being sent by another copy"
        ) from exc


def schedule_purchase(order_id: int) -> None:
    """Queue the order's ``purchase`` for after the commit, with the moment
    of the purchase: now, as ``order_paid`` is sent when the payment is
    recorded, or, for an order paid offline, when ``order_created`` is sent
    (``ga4_mp.signals``).

    ``dispatch_on_commit`` pins the schema for the paths that send
    ``order_paid`` outside a request (a webhook replay, a courier's
    remittance).
    """
    purchased_at_micros = int(timezone.now().timestamp() * _MICROS_PER_SECOND)
    tenant_celery.dispatch_on_commit(
        dispatch_purchase_event, [order_id, purchased_at_micros]
    )


STALE_PENDING_ERROR_MESSAGE = "GA4 purchase send retries ran out"


def _stale_pending_age() -> timedelta:
    """How long a ``PENDING`` row can still have retries left: the worst
    case of every retry waiting ``retry_backoff_max`` plus each attempt's
    request timeout."""
    attempts = dispatch_purchase_event.max_retries + 1
    return timedelta(
        seconds=(
            dispatch_purchase_event.max_retries
            * dispatch_purchase_event.retry_backoff_max
            + attempts * settings.GA4_MP_TIMEOUT_SECONDS
        )
    )


@shared_task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def fail_stale_pending_ga4_mp_events() -> dict[str, int]:
    """Move ``PENDING`` rows whose retries can no longer be running to
    ``FAILED``: a final automatic retry that fails on a database error
    before ``_send_once`` writes leaves the row ``PENDING`` with no retry
    left.

    Runs per tenant through
    ``tenant.tasks.fanout_fail_stale_pending_ga4_mp_events``.
    """
    now = timezone.now()
    cutoff = now - _stale_pending_age()
    updated = Ga4MpEventLog.objects.filter(
        status=Ga4MpEventStatus.PENDING,
        updated_at__lt=cutoff,
    ).update(
        status=Ga4MpEventStatus.FAILED,
        error_message=STALE_PENDING_ERROR_MESSAGE,
        updated_at=now,
    )
    if updated:
        logger.warning(
            "ga4_mp: marked %s stale PENDING event log rows as FAILED",
            updated,
        )
    return {"failed": updated}


@shared_task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_ga4_mp_event_logs() -> dict[str, int]:
    """Delete log rows older than ``GA4_MP_EVENT_LOG_RETENTION_DAYS``.

    Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_ga4_mp_event_logs``.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.GA4_MP_EVENT_LOG_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        Ga4MpEventLog.objects.filter(created_at__lt=cutoff)
    )
    if deleted:
        logger.info("Purged %s GA4 event log rows", deleted)
    return {"deleted": deleted}
