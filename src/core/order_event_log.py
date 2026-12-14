"""Shared failure recording for per-order outbound event senders.

A sender task (GA4 Measurement Protocol today; Google Ads next) owns a
one-row-per-order event log whose initial status is ``PENDING``. While the
task retries transient errors the row stays ``PENDING`` so the next attempt
can send. When the last attempt fails on a database error before the task
can write the row, the row would stay ``PENDING`` with no retry left.

Why a task base class (``OrderEventSenderTask``) instead of a per-task
helper or a time-window sweep:

* A time-window sweep guesses "retries ran out" from age, so a retry
  delayed in a busy queue past that window gets marked ``FAILED`` and then
  skipped without ever sending.
* Celery calls ``Task.on_failure`` only when a task fails for good (retries
  exhausted or a non-retried error), never on a retry. Putting the hook on
  a ``MonitoredTask`` subclass lets every order-event sender opt in by
  setting ``base=OrderEventSenderTask`` and
  ``event_log_model="<app>.<Model>"`` on ``@shared_task``, keeping
  ``MonitoredTask.on_failure``'s logging and queuing
  ``mark_order_event_log_failed`` in the store's schema.
"""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task
from django.apps import apps
from django.utils import timezone

from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_DB_ERRORS

logger = logging.getLogger(__name__)

PENDING_STATUS = "pending"
FAILED_STATUS = "failed"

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
    ``MonitoredTask`` (``TenantTask``) and retries ``TRANSIENT_DB_ERRORS``
    so a database outage does not leave the row stuck ``PENDING``.
    """
    model = apps.get_model(model_label)
    updated = model.objects.filter(
        order_id=order_id,
        status=PENDING_STATUS,
    ).update(
        status=FAILED_STATUS,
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
    schema so the row cannot remain ``PENDING`` after a database error.
    """

    event_log_model: str = ""

    def on_failure(
        self,
        exc: BaseException,
        task_id: str,
        args: Any,
        kwargs: Any,
        einfo: Any,
    ) -> None:
        super().on_failure(exc, task_id, args, kwargs, einfo)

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
