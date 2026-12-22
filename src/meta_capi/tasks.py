"""Celery tasks for dispatching Meta Conversions API events.

Why every CAPI dispatch is async:
* The HTTP round-trip to graph.facebook.com is 100-300ms even on a
  warm path. Tying that to the request thread (or worse, a webhook
  handler that already has a Stripe HTTP timeout breathing down its
  neck) is asking for tail-latency pain.
* Meta's API has occasional 5xx blips and rate-limit responses. The
  Celery retry-with-backoff pattern handles both cleanly.
* Bad credentials (``MetaCapiConfigError``) mark the log row FAILED
  and log, without retrying or crashing.

Idempotency: each task is keyed by ``event_id``. If a row in
``MetaCapiEventLog`` with that id is already ``SENT`` we short-circuit:
the repeat is logged and returns without touching the row or calling
Meta. This makes payment-webhook redeliveries safe. The Purchase of an
order placed offline is sent at ``order_created`` only: the ``order_paid``
receiver ignores those orders (``Order.placed_offline``). The check and the
send run under an advisory lock on the event, so two copies at the same
moment send once.

Every id is fixed before the task runs again: the browser-minted one when
the order carries it, else the order's number (Purchase, InitiateCheckout);
the browser-minted one when the signup request carries it, else the account's
number (CompleteRegistration); and the ledger's REFUND row (Refund). A task
queued after a commit can run more than once (docs/deferred-dispatch.md), and
a fresh id per run was a second event at Meta.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

from celery import shared_task
from django.conf import settings
from django.db import connection
from django.utils import timezone

from core.cache_backend import BurstLogger
from core.db.locks import LockWaitRanOut, held_across_calls
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import TRANSIENT_DB_ERRORS
from meta_capi.client import MetaCapiClient
from meta_capi.events import StandardEvent
from meta_capi.exceptions import (
    MetaCapiConfigError,
    MetaCapiError,
    MetaCapiTransientError,
)
from meta_capi.models import MetaCapiEventLog, MetaCapiEventStatus
from meta_capi.services import (
    build_browse_event,
    build_complete_registration_event,
    build_initiate_checkout_event,
    build_purchase_event,
    build_refund_event,
    is_capi_enabled,
    should_dispatch_for_order,
)
from order.models.order import Order
from product.models.product import Product
from tenant.celery import dispatch_on_commit
from user.models.account import UserAccount

logger = logging.getLogger(__name__)

# A product view raises one of these each: a revoked token or a Meta outage
# would otherwise write an ERROR, and page, per view. The event log row of
# each holds its error.
_browse_failures = BurstLogger(
    "meta_capi: browse event %s not sent: %s "
    "(%s similar failure(s) suppressed in the last %ss)",
    target=logger,
)

# What the visitor's browser sent: masked wherever a task's arguments are
# shown.
_VISITOR_KWARGS = frozenset(
    {"fbp", "fbc", "client_ip_address", "client_user_agent"}
)


def _log_permanent_failure(event_id: str, exc: Exception) -> None:
    logger.error("meta_capi: permanent failure for %s: %s", event_id, exc)


_UNHASHED_PII_USER_DATA_KEYS = (
    "client_ip_address",
    "client_user_agent",
    "fbp",
    "fbc",
)


def _serialize_event_payload(event: Any) -> dict[str, Any]:
    """Serialize the SDK Event to a dict for ``MetaCapiEventLog.payload``
    (incident replay).

    User identifiers (em/ph/…) are SHA-256 hashed by the SDK, but CAPI does
    NOT hash ``client_ip_address`` / ``client_user_agent`` / the ``_fbp`` /
    ``_fbc`` cookies — those go to Meta in the clear. We strip them from the
    persisted copy so the audit log holds no plaintext PII (G0200).
    ``normalize()`` returns a fresh dict (and the client re-normalizes from
    the event on send), so mutating it here does not affect what is sent.
    """
    try:
        normalized = event.normalize()
    except Exception:  # pragma: no cover — defensive
        return {}
    if not isinstance(normalized, dict):
        return {}
    user_data = normalized.get("user_data")
    if isinstance(user_data, dict):
        for key in _UNHASHED_PII_USER_DATA_KEYS:
            user_data.pop(key, None)
    return normalized


def _dispatch(
    *,
    event: Any,
    event_id: str,
    event_name: str,
    order_id: int | None,
    user_id: int | None,
    on_permanent_failure: Callable[[str, Exception], None],
) -> None:
    """Send one event and persist the audit row.

    Raises MetaCapiTransientError so Celery's autoretry kicks in;
    permanent MetaCapiError leaves a FAILED log row, is handed to
    ``on_permanent_failure`` and is not retried.

    Two copies of a task can send the same event at the same moment (the
    sweep's copy of a publish and the message it wrote), and Meta's own
    deduplication of a server event sent twice is not something to count
    on. So the SENT check and the send run under an advisory lock on the
    event (``core.db.locks.held_across_calls``): the copy that waits finds
    the row SENT. A copy whose wait runs out (the holder is still waiting on
    Meta) retries like a 5xx, and its next attempt finds the row SENT.
    """
    try:
        with held_across_calls(
            f"meta_capi.event:{connection.schema_name}:{event_id}"
        ):
            _dispatch_once(
                event=event,
                event_id=event_id,
                event_name=event_name,
                order_id=order_id,
                user_id=user_id,
                on_permanent_failure=on_permanent_failure,
            )
    except LockWaitRanOut as exc:
        raise MetaCapiTransientError(
            f"Meta CAPI event {event_id} is being sent by another copy"
        ) from exc


def _dispatch_once(
    *,
    event: Any,
    event_id: str,
    event_name: str,
    order_id: int | None,
    user_id: int | None,
    on_permanent_failure: Callable[[str, Exception], None],
) -> None:
    # Idempotency check — if the row exists and is SENT, we're done.
    existing = MetaCapiEventLog.objects.filter(event_id=event_id).first()
    if existing and existing.status == MetaCapiEventStatus.SENT:
        logger.info(
            "meta_capi: event %s already SENT (log=%s), skipping",
            event_id,
            existing.id,
        )
        return

    log_row, _ = MetaCapiEventLog.objects.update_or_create(
        event_id=event_id,
        defaults={
            "event_name": event_name,
            "order_id": order_id,
            "user_id": user_id,
            "status": MetaCapiEventStatus.PENDING,
            "payload": _serialize_event_payload(event),
        },
    )

    try:
        response = MetaCapiClient().send([event])
    except MetaCapiTransientError as exc:
        log_row.status = MetaCapiEventStatus.FAILED
        log_row.error_message = str(exc)[:1000]
        log_row.save(update_fields=["status", "error_message", "updated_at"])
        # Re-raise so Celery autoretries. The next attempt will flip
        # the row back to PENDING via update_or_create above.
        raise
    except (MetaCapiError, MetaCapiConfigError) as exc:
        log_row.status = MetaCapiEventStatus.FAILED
        log_row.error_message = str(exc)[:1000]
        log_row.save(update_fields=["status", "error_message", "updated_at"])
        on_permanent_failure(event_id, exc)
        return

    log_row.status = MetaCapiEventStatus.SENT
    log_row.fbtrace_id = response.fbtrace_id[:128]
    log_row.events_received = response.events_received
    log_row.error_message = ""
    log_row.save(
        update_fields=[
            "status",
            "fbtrace_id",
            "events_received",
            "error_message",
            "updated_at",
        ]
    )


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(MetaCapiTransientError,),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    ignore_result=True,
)
def dispatch_purchase_event(self, order_id: int) -> None:
    """Send Purchase to Meta for ``order_id``.

    Scheduled on commit by ``meta_capi.signals`` — on ``order_paid``,
    and on ``order_created`` for an order placed offline
    (``Order.placed_offline``) — so the order is guaranteed visible by
    the time this runs.
    """
    if not is_capi_enabled():
        logger.debug(
            "meta_capi: disabled, skipping Purchase for order %s", order_id
        )
        return

    try:
        order = Order.objects.select_related("user", "country").get(pk=order_id)
    except Order.DoesNotExist:
        logger.warning(
            "meta_capi: order %s vanished before Purchase dispatch", order_id
        )
        return

    if not should_dispatch_for_order(order):
        logger.info(
            "meta_capi: ad consent not granted for order %s, skipping Purchase",
            order_id,
        )
        return

    event, event_id = build_purchase_event(order)
    _dispatch(
        event=event,
        event_id=event_id,
        event_name=str(StandardEvent.PURCHASE),
        order_id=order.id,
        user_id=order.user_id,
        on_permanent_failure=_log_permanent_failure,
    )


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(MetaCapiTransientError,),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    ignore_result=True,
)
def dispatch_initiate_checkout_event(self, order_id: int) -> None:
    if not is_capi_enabled():
        return

    try:
        order = Order.objects.select_related("user", "country").get(pk=order_id)
    except Order.DoesNotExist:
        return

    if not should_dispatch_for_order(order):
        return

    event, event_id = build_initiate_checkout_event(order)
    _dispatch(
        event=event,
        event_id=event_id,
        event_name=str(StandardEvent.INITIATE_CHECKOUT),
        order_id=order.id,
        user_id=order.user_id,
        on_permanent_failure=_log_permanent_failure,
    )


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(MetaCapiTransientError,),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    ignore_result=True,
)
def dispatch_refund_event(
    self, order_id: int, amount: str | None = None, *, refund_id: int
) -> None:
    if not is_capi_enabled():
        return

    try:
        order = Order.objects.select_related("user", "country").get(pk=order_id)
    except Order.DoesNotExist:
        return

    if not should_dispatch_for_order(order):
        return

    refund_amount = Decimal(amount) if amount else None
    event, event_id = build_refund_event(
        order, refund_amount, refund_id=refund_id
    )
    _dispatch(
        event=event,
        event_id=event_id,
        event_name="Refund",
        order_id=order.id,
        user_id=order.user_id,
        on_permanent_failure=_log_permanent_failure,
    )


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(MetaCapiTransientError,),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    ignore_result=True,
    # A stored failure row keeps the task's arguments, a visitor's address
    # and click ids among them. The event log has the failure, without them.
    store_errors_even_if_ignored=False,
    sensitive_kwargs=_VISITOR_KWARGS,
)
def dispatch_complete_registration_event(
    self,
    user_id: int,
    *,
    fbp: str | None = None,
    fbc: str | None = None,
    client_ip_address: str | None = None,
    client_user_agent: str | None = None,
    event_source_url: str | None = None,
    event_id: str | None = None,
) -> None:
    if not is_capi_enabled():
        return

    try:
        user = UserAccount.objects.get(pk=user_id)
    except UserAccount.DoesNotExist:
        return

    event, eid = build_complete_registration_event(
        user,
        fbp=fbp,
        fbc=fbc,
        client_ip_address=client_ip_address,
        client_user_agent=client_user_agent,
        event_source_url=event_source_url,
        event_id=event_id,
    )
    _dispatch(
        event=event,
        event_id=eid,
        event_name=str(StandardEvent.COMPLETE_REGISTRATION),
        order_id=None,
        user_id=user.id,
        on_permanent_failure=_log_permanent_failure,
    )


@shared_task(
    base=MonitoredTask,
    bind=True,
    autoretry_for=(MetaCapiTransientError,),
    retry_backoff=10,
    retry_backoff_max=600,
    retry_jitter=True,
    # Fewer than the order events: one is queued per product view, and in a
    # Meta outage each retry holds a worker for up to the request timeout.
    max_retries=2,
    ignore_result=True,
    # A stored failure row keeps the task's arguments, a visitor's address
    # and click ids among them. The event log has the failure, without them.
    store_errors_even_if_ignored=False,
    sensitive_kwargs=_VISITOR_KWARGS,
)
def dispatch_browse_event(
    self,
    *,
    event_name: str,
    product_id: int,
    quantity: int,
    language: str,
    event_id: str,
    event_time: int,
    fbp: str | None,
    fbc: str | None,
    client_ip_address: str | None,
    client_user_agent: str | None,
) -> None:
    """Send one ViewContent or AddToCart (``meta_capi.browse``).

    Consent was checked on the request that queued it. After the last retry
    a Meta outage ends the task without failing it.
    """
    if not is_capi_enabled():
        return

    product = Product.objects.filter(pk=product_id).first()
    if product is None:
        return

    event = build_browse_event(
        StandardEvent(event_name),
        product,
        quantity=quantity,
        language=language,
        event_id=event_id,
        event_time=event_time,
        fbp=fbp,
        fbc=fbc,
        client_ip_address=client_ip_address,
        client_user_agent=client_user_agent,
    )
    try:
        _dispatch(
            event=event,
            event_id=event_id,
            event_name=event_name,
            order_id=None,
            user_id=None,
            on_permanent_failure=_browse_failures.report,
        )
    except MetaCapiTransientError as exc:
        # A task that failed would page, once per product view.
        if self.request.retries < self.max_retries:
            raise
        _browse_failures.report(event_id, exc)


def schedule_purchase(order_id: int) -> None:
    """Schedule the CAPI purchase event for after the commit.

    The schema hand-off matters here specifically because the Stripe
    replay and manual-reprocess paths dispatch from outside the
    request's schema context — see ``dispatch_on_commit``.
    """
    dispatch_on_commit(dispatch_purchase_event, [order_id])


def schedule_initiate_checkout(order_id: int) -> None:
    dispatch_on_commit(dispatch_initiate_checkout_event, [order_id])


def schedule_refund(
    order_id: int, refund_id: int, amount: Decimal | None
) -> None:
    amount_str = str(amount) if amount is not None else None
    dispatch_on_commit(
        dispatch_refund_event, [order_id, amount_str], {"refund_id": refund_id}
    )


@shared_task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_meta_capi_event_logs() -> dict[str, int]:
    """Delete delivery rows older than ``META_CAPI_EVENT_LOG_RETENTION_DAYS``.

    Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_meta_capi_event_logs``.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.META_CAPI_EVENT_LOG_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        MetaCapiEventLog.objects.filter(created_at__lt=cutoff)
    )
    if deleted:
        logger.info("Purged %s Meta CAPI event log rows", deleted)
    return {"deleted": deleted}
