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
  stays ``PENDING`` for the retry, and the last attempt ends it ``FAILED``.

The log row is duck-typed: it has ``order_id``, ``status``, ``skip_reason``,
``http_status``, ``error_message`` and ``payload``, and the caller sets
``payload`` before ``send_and_record``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol

from django.db import models
from django.utils.translation import gettext_lazy as _

_HTTP_OK_FROM = 200
_HTTP_OK_BELOW = 300


class EventStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    SENT = "sent", _("Sent")
    FAILED = "failed", _("Failed")
    SKIPPED = "skipped", _("Skipped")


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
    transient_error: type[Exception],
    request_error: type[Exception],
    service: str,
    logger: logging.Logger,
    prefix: str,
    final_attempt: bool,
) -> None:
    """Call *send* (it returns the HTTP status that came back) and record
    the outcome on *log*.

    Raises *transient_error* again after recording it, for the task's retry.
    """
    fields = ["payload", "error_message", "status", "updated_at"]
    try:
        http_status = send()
    except transient_error as exc:
        # The retry finds the row PENDING; the last attempt ends it.
        log.error_message = str(exc)
        if final_attempt:
            log.status = EventStatus.FAILED
        log.save(update_fields=fields)
        raise
    except request_error as exc:
        log.status = EventStatus.FAILED
        log.error_message = str(exc)
        log.save(update_fields=fields)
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
    log.save(update_fields=[*fields, "http_status"])
