"""Celery tasks: the Google Ads purchase of a paid order, and the log's purge.

Why the send is async: the round trip to Google is a request the paying
shopper's webhook has no business waiting on.

Idempotency: ``GoogleAdsDmEventLog`` has one row per order. The task claims
it under an advisory lock on the order, and a row that is not ``PENDING``
ends the task, so a second ``order_paid``, a redelivered message or the
sweep's copy of a publish (``docs/deferred-dispatch.md``) sends nothing.
Google deduplicates on ``transactionId`` within the conversion action, which
covers the one case a lock cannot: a send whose answer was lost.

Retry: when no HTTP answer came back, a token call was answered 408, 429 or
any 5xx, or Google answered with a status its error guide says to retry
(``GoogleAdsDmTransientError``, raised by ``google_ads_dm.client``). The Data Manager API fails a whole request that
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
from core.monitored_task import MonitoredTask
from core.order_event_log import EventStatus, OrderEventSenderTask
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
        try:
            answer = client.send(body)
        except GoogleAdsDmTransientError as exc:
            answer = exc.answer
            raise
        return answer.status

    def keep_answer() -> list[str]:
        # An attempt that leaves the row PENDING for its retry has no
        # verdict to keep.
        if answer is None or log.status == EventStatus.PENDING:
            return []
        return _set_answer_fields(log, answer)

    order_event_log.send_and_record(
        log,
        post,
        set_sender_fields=keep_answer,
        transient_error=GoogleAdsDmTransientError,
        request_error=GoogleAdsDmRequestError,
        service="Google Ads",
        logger=logger,
        prefix=_LOG_PREFIX,
        final_attempt=final_attempt,
    )


def _set_answer_fields(
    log: GoogleAdsDmEventLog, answer: client.IngestAnswer
) -> list[str]:
    """Put Google's own words on a row that is ending, and return the fields
    set: the HTTP status, the request id of an accepted request, or the
    message and the fields of a refusal or of the last retryable answer. Log
    a WARNING for each optional field Google did not accept."""
    for field, description in answer.field_warnings:
        logger.warning(
            "%s: Google did not accept %s of order %s's purchase: %s",
            _LOG_PREFIX,
            field,
            log.order_id,
            description,
        )
    log.http_status = answer.status
    if log.status == EventStatus.SENT:
        log.request_id = answer.request_id[:_REQUEST_ID_MAX_LENGTH]
        return ["http_status", "request_id"]
    if detail := answer.error_detail:
        log.error_message = f"{log.error_message}: {detail}"[
            :_ERROR_MESSAGE_MAX_LENGTH
        ]
    return ["http_status"]


@shared_task(
    base=OrderEventSenderTask,
    event_log_model="google_ads_dm.GoogleAdsDmEventLog",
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
    visible by the time this runs. A copy that waits too long for the one
    holding the order's send lock raises ``LockWaitRanOut``, a transient
    database error: it is retried, and the next attempt finds the row done.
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

    with self.holding_send_lock(
        f"google_ads_dm.order:{db.connection.schema_name}:{order_id}"
    ):
        _send_once(
            order,
            purchased_at_micros=purchased_at_micros,
            final_attempt=self.request.retries >= self.max_retries,
        )


def schedule_purchase(order_id: int) -> None:
    """Queue the order's purchase for after the commit, with the moment of
    the purchase (``OrderQuerySet.with_purchase_time``): when the order was
    paid, or, for an order placed offline, when it was placed.

    ``dispatch_on_commit`` pins the schema for the paths that send
    ``order_paid`` outside a request (a webhook replay, a courier's
    remittance).
    """
    purchased_at = (
        Order.objects.with_purchase_time()
        .filter(pk=order_id)
        .values_list("purchase_time", flat=True)
        .first()
    )
    if purchased_at is None:
        # The signal was sent for an order that holds no record of its
        # payment.
        logger.error(
            "google_ads_dm: order %s has no purchase time, its purchase is "
            "not sent",
            order_id,
        )
        return
    purchased_at_micros = int(purchased_at.timestamp() * _MICROS_PER_SECOND)
    tenant_celery.dispatch_on_commit(
        dispatch_purchase_event, [order_id, purchased_at_micros]
    )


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
