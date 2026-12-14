"""Celery tasks: the Google Ads purchase of a paid order, and the log's purge.

Why the send is async: the round trip to Google is a request the paying
shopper's webhook has no business waiting on.

Idempotency: ``GoogleAdsDmEventLog`` has one row per order. The task claims
it under an advisory lock on the order, and a row that is not ``PENDING``
ends the task, so a second ``order_paid``, a redelivered message or the
sweep's copy of a publish (``docs/deferred-dispatch.md``) sends nothing.
Google deduplicates on ``transactionId`` within the conversion action, which
covers the one case a lock cannot: a send whose answer was lost.

Retry: when no HTTP answer came back, or Google answered with a status its
error guide says to retry (``GoogleAdsDmTransientError``, raised by
``google_ads_dm.client``). The Data Manager API fails a whole request that
does not validate, so any other answer ends the task: 2xx is ``SENT`` and
any other is ``FAILED``. The recording rules are ``core.order_event_log``'s.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from celery import shared_task
from django import db
from django.conf import settings
from django.utils import timezone

from core import order_event_log
from core.db.locks import LockWaitRanOut, held_across_calls
from core.monitored_task import MonitoredTask
from core.order_event_log import EventStatus
from core.retention import delete_in_batches
from core.retry import TRANSIENT_DB_ERRORS
from google_ads_dm import client
from google_ads_dm.exceptions import (
    GoogleAdsDmRequestError,
    GoogleAdsDmTransientError,
)
from google_ads_dm.models import GoogleAdsDmEventLog, GoogleAdsDmSkipReason
from google_ads_dm.services import (
    build_purchase_body,
    google_ads_context,
    has_identifier,
    is_google_ads_dm_enabled,
    loggable_body,
)
from order.models.order import Order
from tenant import celery as tenant_celery

logger = logging.getLogger(__name__)

_MICROS_PER_SECOND = 1_000_000
_LOG_PREFIX = "google_ads_dm"
_REQUEST_ID_MAX_LENGTH = GoogleAdsDmEventLog._meta.get_field(
    "request_id"
).max_length
# ``error_message`` is a TextField, so the database sets no bound on Google's
# text: one request carries one event, which has few violations, and the
# bound keeps a verbose answer from filling the row.
_ERROR_MESSAGE_MAX_LENGTH = 2000


def _send_once(
    order: Order, *, purchased_at_micros: int, final_attempt: bool
) -> None:
    log, _ = GoogleAdsDmEventLog.objects.get_or_create(order=order)
    if not order_event_log.is_pending(
        log, logger=logger, prefix=_LOG_PREFIX, order_pk=order.pk
    ):
        return

    context = google_ads_context(order)
    if context is None:
        order_event_log.skip(
            log,
            GoogleAdsDmSkipReason.NO_CONTEXT,
            logger=logger,
            prefix=_LOG_PREFIX,
        )
        return
    if not has_identifier(order, context):
        order_event_log.skip(
            log,
            GoogleAdsDmSkipReason.NO_IDENTIFIER,
            logger=logger,
            prefix=_LOG_PREFIX,
        )
        return

    body = build_purchase_body(
        order, context, purchased_at_micros=purchased_at_micros
    )
    log.payload = loggable_body(body)
    answer: client.IngestAnswer | None = None

    def post() -> int:
        nonlocal answer
        answer = client.send(body)
        return answer.status

    order_event_log.send_and_record(
        log,
        post,
        transient_error=GoogleAdsDmTransientError,
        request_error=GoogleAdsDmRequestError,
        service="Google Ads",
        logger=logger,
        prefix=_LOG_PREFIX,
        final_attempt=final_attempt,
    )
    if answer is not None:
        _keep_answer(log, answer)


def _keep_answer(log: GoogleAdsDmEventLog, answer: client.IngestAnswer) -> None:
    """Add Google's own words to the row ``send_and_record`` ended: the
    request id of an accepted request, the message and the fields of a
    refusal, and a WARNING for each optional field Google did not accept."""
    for field, description in answer.field_warnings:
        logger.warning(
            "%s: Google did not accept %s of order %s's purchase: %s",
            _LOG_PREFIX,
            field,
            log.order_id,
            description,
        )
    if log.status == EventStatus.SENT:
        log.request_id = answer.request_id[:_REQUEST_ID_MAX_LENGTH]
        fields = ["request_id"]
    else:
        detail = answer.error_detail
        if not detail:
            return
        log.error_message = f"{log.error_message}: {detail}"[
            :_ERROR_MESSAGE_MAX_LENGTH
        ]
        fields = ["error_message"]
    log.save(update_fields=[*fields, "updated_at"])


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(GoogleAdsDmTransientError, *TRANSIENT_DB_ERRORS),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    ignore_result=True,
)
def dispatch_purchase_event(
    self, order_id: int, purchased_at_micros: int
) -> None:
    """Send the Google Ads purchase of ``order_id``, made at
    ``purchased_at_micros`` (Unix time in microseconds, fixed when the signal
    was sent so every copy and retry reports the same moment).

    Scheduled on commit by ``google_ads_dm.signals``, so the order is
    visible by the time this runs.
    """
    if not is_google_ads_dm_enabled():
        logger.info(
            "google_ads_dm: off or not configured, purchase of order %s "
            "not sent",
            order_id,
        )
        return

    try:
        order = Order.objects.get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning(
            "google_ads_dm: order %s vanished before its purchase was sent",
            order_id,
        )
        return

    try:
        with held_across_calls(
            f"google_ads_dm.order:{db.connection.schema_name}:{order_id}"
        ):
            _send_once(
                order,
                purchased_at_micros=purchased_at_micros,
                final_attempt=self.request.retries >= self.max_retries,
            )
    except LockWaitRanOut as exc:
        # The holder is still waiting on Google; the next attempt finds its
        # row done.
        raise GoogleAdsDmTransientError(
            f"The purchase of order {order_id} is being sent by another copy"
        ) from exc


def schedule_purchase(order_id: int) -> None:
    """Queue the order's purchase for after the commit, with the moment of
    the purchase: now, as ``order_paid`` is sent when the payment is
    recorded, or, for an order paid offline, when ``order_created`` is sent
    (``google_ads_dm.signals``).

    ``dispatch_on_commit`` pins the schema for the paths that send
    ``order_paid`` outside a request (a webhook replay, a courier's
    remittance).
    """
    purchased_at_micros = int(timezone.now().timestamp() * _MICROS_PER_SECOND)
    tenant_celery.dispatch_on_commit(
        dispatch_purchase_event, [order_id, purchased_at_micros]
    )


STALE_PENDING_ERROR_MESSAGE = "Google Ads purchase send retries ran out"


@shared_task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def fail_stale_pending_google_ads_dm_events() -> dict[str, int]:
    """Move ``PENDING`` rows whose retries can no longer be running to
    ``FAILED``: a final automatic retry that fails on a database error
    before ``_send_once`` writes leaves the row ``PENDING`` with no retry
    left.

    Runs per tenant through
    ``tenant.tasks.fanout_fail_stale_pending_google_ads_dm_events``.
    """
    updated = order_event_log.fail_stale_pending(
        GoogleAdsDmEventLog.objects.all(),
        task=dispatch_purchase_event,
        timeout_seconds=settings.GOOGLE_ADS_DM_TIMEOUT_SECONDS,
        error_message=STALE_PENDING_ERROR_MESSAGE,
    )
    if updated:
        logger.warning(
            "google_ads_dm: marked %s stale PENDING event log rows as FAILED",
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
def purge_expired_google_ads_dm_event_logs() -> dict[str, int]:
    """Delete log rows older than ``GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS``.

    Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_google_ads_dm_event_logs``.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.GOOGLE_ADS_DM_EVENT_LOG_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        GoogleAdsDmEventLog.objects.filter(created_at__lt=cutoff)
    )
    if deleted:
        logger.info("Purged %s Google Ads event log rows", deleted)
    return {"deleted": deleted}
