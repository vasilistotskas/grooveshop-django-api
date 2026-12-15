"""What becomes of an order's server-side event, one log row per order.

Shared by the senders that report a paid order to an advertising platform
from the server (``ga4_mp``, ``google_ads_dm``). Each has its own log table
and its own request; what is the same is the rule for recording an answer,
so it is written once here:

* a row's status ends at ``SENT`` (an HTTP 2xx came back), ``FAILED`` (any
  other answer, or a request that could not be made) or ``SKIPPED`` (the
  order was not eligible); ``PENDING`` is the only status a task acts on,
  which is what makes a second copy of the task send nothing;
* a failure the client calls transient (``transient_error``: no answer, or a
  status the service says to retry) is the one retried: the row
  stays ``PENDING`` for the retry, and the last attempt ends it ``FAILED``;
* a send that fails for good (retries run out, or an error it does not
  retry) records itself: its task's base, ``OrderEventSenderTask``, queues
  ``mark_order_event_log_failed`` from Celery's ``on_failure``, which never
  runs on a retry. A row is never failed by its age, so a retry delayed in a
  busy queue is never cut short. Only an attempt that held the order's send
  lock (``OrderEventSenderTask.holding_send_lock``) ends the row: one that
  failed before taking it (its wait ran out, or the database failed first)
  records nothing, as another copy may hold the row and still be retrying.

In these rare cases a row stays ``PENDING``:

* Celery cannot publish the retry message: ``Task.retry`` raises ``Reject``,
  which goes to ``handle_reject``, not ``on_failure``;
* the hard time limit fires: ``on_failure`` runs in the worker's main
  process, which never ran the attempt, so it is not the lock's holder;
* ``mark_order_event_log_failed`` cannot be published, or the database stays
  down for longer than its retries;
* the last attempt fails before it takes the order's send lock, and no other
  copy ends the row (with one copy, a row an earlier attempt left for its
  retry).

A send that fails for good before its row exists leaves no row, only the
ERROR log.

The log row is duck-typed: it has ``order_id``, ``status``, ``skip_reason``,
``http_status``, ``error_message`` and ``payload``, and the caller sets
``payload`` before ``send_and_record``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from celery import shared_task
from django.apps import apps
from django.conf import settings
from django.core.checks import Error
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.db.locks import held_across_calls
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_DB_ERRORS

logger = logging.getLogger(__name__)

# Whether the running attempt of an ``OrderEventSenderTask`` took the
# order's send lock. A context variable, not an attribute of
# ``Task.request``: outside a worker (``Task.apply``, the tests) Celery runs
# the task under a request of its own that is gone by ``on_failure``.
_attempt_held_send_lock: ContextVar[bool] = ContextVar(
    "order_event_attempt_held_send_lock", default=False
)

_HTTP_OK_FROM = 200
_HTTP_OK_BELOW = 300


class EventStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    SENT = "sent", _("Sent")
    FAILED = "failed", _("Failed")
    SKIPPED = "skipped", _("Skipped")


def retention_errors(*, name: str, days: int, error_id: str) -> list[Error]:
    """A sender's system check of its log retention setting *name*, set to
    *days*.

    A ``SENT`` row is what stops a second send, and a publish the broker
    refused is replayed for up to ``DEFERRED_DISPATCH_RETENTION_DAYS``
    (``docs/deferred-dispatch.md``): a row purged sooner than that lets the
    replayed copy send the event again.
    """
    window = settings.DEFERRED_DISPATCH_RETENTION_DAYS
    if days >= window:
        return []
    return [
        Error(
            f"{name} is {days}, shorter than the deferred-dispatch replay "
            f"window (DEFERRED_DISPATCH_RETENTION_DAYS, {window}).",
            hint=f"Set {name} to {window} or more.",
            id=error_id,
        )
    ]


class EventLogRow(Protocol):
    order_id: int | None
    status: str
    skip_reason: str
    http_status: int | None
    error_message: str
    payload: dict

    def save(self, *, update_fields: list[str]) -> None: ...


def is_pending(
    log: EventLogRow, *, logger: logging.Logger, prefix: str, order_pk: int
) -> bool:
    """Whether the task still has work on *log*; a row already ended is
    logged and left alone."""
    if log.status == EventStatus.PENDING:
        return True
    logger.info(
        "%s: purchase of order %s already %s, skipping",
        prefix,
        order_pk,
        log.status,
    )
    return False


def skip(
    log: EventLogRow, reason: str, *, logger: logging.Logger, prefix: str
) -> None:
    """End *log* as ``SKIPPED`` for *reason*."""
    log.status = EventStatus.SKIPPED
    log.skip_reason = reason
    log.save(update_fields=["status", "skip_reason", "updated_at"])
    logger.info(
        "%s: purchase of order %s not sent (%s)", prefix, log.order_id, reason
    )


def send_and_record(
    log: EventLogRow,
    send: Callable[[], int],
    *,
    set_sender_fields: Callable[[], Sequence[str]],
    transient_error: type[Exception],
    request_error: type[Exception],
    service: str,
    logger: logging.Logger,
    prefix: str,
    final_attempt: bool,
) -> None:
    """Call *send* (it returns the HTTP status that came back) and record
    the outcome on *log* in one save.

    *set_sender_fields* is called once the outcome is on the row and before
    that save: it sets what only this sender keeps of its service's answer
    and returns those fields' names, so they are stored with the status or
    not at all.

    Raises *transient_error* again after recording it, for the task's retry.
    """

    def record(*fields: str) -> None:
        log.save(
            update_fields=[
                "payload",
                "error_message",
                "status",
                "updated_at",
                *fields,
                *set_sender_fields(),
            ]
        )

    try:
        http_status = send()
    except transient_error as exc:
        # The retry finds the row PENDING; the last attempt ends it.
        log.error_message = str(exc)
        if final_attempt:
            log.status = EventStatus.FAILED
        record()
        raise
    except request_error as exc:
        log.status = EventStatus.FAILED
        log.error_message = str(exc)
        record()
        logger.error(
            "%s: purchase of order %s could not be sent: %s",
            prefix,
            log.order_id,
            exc,
        )
        return

    log.http_status = http_status
    if _HTTP_OK_FROM <= http_status < _HTTP_OK_BELOW:
        log.status = EventStatus.SENT
        log.error_message = ""
    else:
        log.status = EventStatus.FAILED
        log.error_message = f"{service} answered HTTP {http_status}"
        logger.error(
            "%s: purchase of order %s refused with HTTP %s",
            prefix,
            log.order_id,
            http_status,
        )
    record("http_status")


#: Initial backoff (seconds) when marking a failed event log row retries
#: after a database outage: long enough to clear a brief failover blip
#: without hammering a recovering database.
MARK_FAILED_RETRY_BACKOFF_SECONDS = 30

#: Cap (seconds) on the exponential backoff between mark-failed retries
#: (10 minutes).
MARK_FAILED_RETRY_BACKOFF_MAX_SECONDS = 600

#: Maximum retries for marking an event log row failed. With a 30 s base
#: and a 600 s cap, ten retries span up to ~65 minutes (30 + 60 + 120 +
#: 240 + 480 + 5 * 600 = 3,930 s; ~33 minutes expected with jitter), long
#: enough to outlast a database outage or maintenance window.
MARK_FAILED_MAX_RETRIES = 10


@shared_task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=MARK_FAILED_RETRY_BACKOFF_SECONDS,
    retry_backoff_max=MARK_FAILED_RETRY_BACKOFF_MAX_SECONDS,
    retry_jitter=True,
    max_retries=MARK_FAILED_MAX_RETRIES,
    ignore_result=True,
)
def mark_order_event_log_failed(
    model_label: str, order_id: int, error_message: str
) -> int:
    """Move an order's event log row from ``PENDING`` to ``FAILED``.

    Idempotent: a row already ``SENT``, ``SKIPPED`` or ``FAILED`` is left
    alone, and a missing row is a no-op. Runs in the store's schema via
    ``MonitoredTask`` (``TenantTask``) and retries ``TRANSIENT_DB_ERRORS``,
    so an outage shorter than its retries does not leave the row ``PENDING``.
    """
    model = apps.get_model(model_label)
    updated = model.objects.filter(
        order_id=order_id,
        status=EventStatus.PENDING,
    ).update(
        status=EventStatus.FAILED,
        error_message=error_message,
        updated_at=timezone.now(),
    )
    if updated:
        logger.warning(
            "order_event_log: marked %s for order %s as FAILED after final "
            "task failure",
            model_label,
            order_id,
        )
    return updated


class OrderEventSenderTask(MonitoredTask):
    """``MonitoredTask`` base for per-order event senders.

    Subclasses (via ``@shared_task(base=OrderEventSenderTask,
    event_log_model="app.Model")``) declare the log model label and pass
    ``order_id`` as their first positional argument or ``order_id`` keyword
    argument. On final failure (retries exhausted or a non-retried error),
    Celery invokes ``on_failure`` once; this keeps ``MonitoredTask``'s
    logging and queues ``mark_order_event_log_failed`` in the store's
    schema, which ends a row still ``PENDING``, after a database error too.

    Only for an attempt that held the order's send lock: the sender sends
    under ``holding_send_lock``. An attempt that failed before taking it (the
    wait for another copy ran out, or the database failed first) never owned
    the row, which may be one the holder is still sending or retrying, and
    failing it would stop the holder.

    It does not cover every path (see the module docstring): when the retry
    message cannot be published Celery calls ``handle_reject`` instead, and
    after the hard time limit ``on_failure`` runs in the worker's main
    process, which never held the lock. A send that fails before its row
    exists leaves no row.
    """

    event_log_model: str = ""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        _attempt_held_send_lock.set(False)
        return super().__call__(*args, **kwargs)

    @contextmanager
    def holding_send_lock(self, key: str) -> Generator[None]:
        """Hold the order's send lock (``held_across_calls`` on *key*) for
        the block, and mark this attempt as its holder, the one that ends the
        row if it fails for good."""
        with held_across_calls(key):
            _attempt_held_send_lock.set(True)
            yield

    def on_failure(
        self,
        exc: BaseException,
        task_id: str,
        args: Any,
        kwargs: Any,
        einfo: Any,
    ) -> None:
        super().on_failure(exc, task_id, args, kwargs, einfo)

        held_send_lock = _attempt_held_send_lock.get()
        _attempt_held_send_lock.set(False)
        if not held_send_lock:
            return

        if not self.event_log_model:
            raise ValueError(
                f"{self.name}: OrderEventSenderTask requires event_log_model"
            )

        order_id = kwargs.get("order_id") if kwargs else None
        if order_id is None and args:
            order_id = args[0]
        if order_id is None:
            logger.error(
                "order_event_log: %s failed without an order_id; cannot mark "
                "%s FAILED",
                self.name,
                self.event_log_model,
            )
            return

        # ``TenantTask.__call__`` has already exited its ``tenant_context``
        # by the time Celery calls ``on_failure``, so ``connection.schema_name``
        # is back to ``public``. Read the store's schema from the task
        # request's headers, the same place ``TenantTask.__call__`` reads it.
        schema_name = (self.request.headers or {}).get("_schema_name")
        if not schema_name:
            logger.error(
                "order_event_log: %s failed for order %s without its store's "
                "schema; cannot mark %s FAILED",
                self.name,
                order_id,
                self.event_log_model,
            )
            return
        mark_order_event_log_failed.apply_async(
            kwargs={
                "model_label": self.event_log_model,
                "order_id": order_id,
                "error_message": str(exc) or type(exc).__name__,
            },
            headers={"_schema_name": schema_name},
        )
