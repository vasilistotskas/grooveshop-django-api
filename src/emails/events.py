"""Applying one verified provider event to its ``EmailLog`` row.

``process`` is what ``emails.tasks.process_provider_event`` runs, in the
schema the event belongs to. The event finds its row by BOTH the ``log`` tag
(our uuid) and ``data.email_id`` (the provider's id), so a valid event can
never update another row, and it is recorded once per ``svix-id``.

The status only moves forward (``RANK``): events arrive out of order, and a
late ``delayed`` must not undo ``delivered``.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Any

from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_tenants.utils import get_public_schema_name, schema_context

from emails import optout, suppression
from emails.models import (
    EVERY_MARKETING_TYPE,
    EmailEvent,
    EmailLog,
    EmailOptOut,
)
from emails.resend import LOG_TAG, SCHEMA_TAG
from emails.status import Status
from tenant.models import Tenant

logger = logging.getLogger(__name__)

#: A fixed token of the provider's (``Permanent``, ``reached_daily_quota``):
#: the only free text of an event that is kept, because a message can quote
#: the address.
_TOKEN = re.compile(r"[A-Za-z_]{1,64}")

PERMANENT = "Permanent"

#: The events about a message we sent, the only ones applied
#: (https://resend.com/docs/webhooks/event-types). ``email.received`` is
#: inbound mail, and the other families are about the account.
MESSAGE_EVENTS = frozenset(
    {
        "email.sent",
        "email.scheduled",
        "email.delivered",
        "email.delivery_delayed",
        "email.bounced",
        "email.complained",
        "email.opened",
        "email.clicked",
        "email.failed",
        "email.suppressed",
    }
)

#: Our ``schema`` tag: a schema name (at most 63 bytes) in the characters a
#: Resend tag value can hold, ASCII letters, digits, ``_`` and ``-``
#: (https://resend.com/docs/api-reference/emails/send-email).
_SCHEMA_NAME = re.compile(r"[A-Za-z0-9_-]{1,63}")

#: How far along a message is; a lower status never replaces a higher one.
RANK = {
    Status.QUEUED: 0,
    Status.SENT: 1,
    Status.DELAYED: 2,
    Status.DELIVERED: 3,
    Status.FAILED: 4,
    Status.BOUNCED: 4,
    Status.PROVIDER_SUPPRESSED: 4,
    Status.COMPLAINED: 5,
}

#: The payload section that holds each event's details.
_SECTION = {
    "email.bounced": "bounce",
    "email.failed": "failed",
    "email.suppressed": "suppressed",
}


class EmailLogNotFound(Exception):
    """No row carries this uuid and provider id (yet): the event can beat
    the send's own write of the id, so the task retries before it gives
    up."""


def queued_form(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The parts of a verified event that :func:`process` reads, the only
    form the receiver queues: its type and time, the provider's message id,
    our ``schema`` and ``log`` tags, and the detail tokens (``_detail``).
    ``None`` when the event is not one to apply, which the receiver drops:
    a type that is not about a message we sent (:data:`MESSAGE_EVENTS`), a
    time that is not a real one, or an id or a tag of another shape (the
    provider's message id and our ``log`` tag are uuids, the ``schema`` tag
    a schema name in the characters a tag can hold).

    A provider event also names the message's recipients and sender
    (``data.to``, ``data.from``), its subject, and in a bounce the
    provider's message, which can quote the address. A task's arguments
    reach its failure log (``MonitoredTask.on_failure``) and its stored
    result, so none of that is queued, and what is queued is checked to
    have the shape it should, so no value of another shape (an address
    where an id belongs) is queued either: :func:`process` gives the same
    outcome for this form as for the whole event.
    """
    kind = payload.get("type")
    if not isinstance(kind, str) or kind not in MESSAGE_EVENTS:
        logger.info("Email event not queued: not about a message we sent")
        return None
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    tags = data.get("tags")
    tags = tags if isinstance(tags, dict) else {}
    created_at = payload.get("created_at")
    email_id = data.get("email_id")
    log = tags.get(LOG_TAG)
    schema = tags.get(SCHEMA_TAG)
    if (
        not _is_time(created_at)
        or not _is_uuid(email_id)
        or not _is_uuid(log)
        or not isinstance(schema, str)
        or not _SCHEMA_NAME.fullmatch(schema)
    ):
        logger.warning(
            "Email event not queued: its time, id or tags are not of the "
            "shape the provider sends"
        )
        return None
    queued: dict[str, Any] = {
        "email_id": email_id,
        "tags": {SCHEMA_TAG: schema, LOG_TAG: log},
    }
    section = _SECTION.get(kind)
    if section is not None:
        queued[section] = _detail(kind, payload)
    return {"type": kind, "created_at": created_at, "data": queued}


def _is_time(value: Any) -> bool:
    """An ISO 8601 time with a zone that names a real moment:
    ``parse_datetime`` answers ``None`` for another format (a bare date
    included) and raises ``ValueError`` for a well-formed impossible one
    (``2026-02-31T12:00:00Z``). A time without a zone, a bare date included
    (``parse_datetime`` reads it as midnight), is refused: it would be stored
    as a moment the provider never named."""
    if not isinstance(value, str):
        return False
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return False
    return parsed is not None and timezone.is_aware(parsed)


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and _uuid_or_none(value) is not None


def _token(value: Any) -> str:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else ""


def _detail(kind: str, payload: dict[str, Any]) -> dict[str, str]:
    """The bounce type and sub-type, the failure reason or the suppression
    type of an event; never an address or a free-text message."""
    section = _SECTION.get(kind)
    block = (payload.get("data") or {}).get(section) if section else None
    if not isinstance(block, dict):
        return {}
    return {
        key: token
        for key in ("type", "subType", "reason")
        if (token := _token(block.get(key)))
    }


def _target_status(kind: str, detail: dict[str, str]) -> Status | None:
    match kind:
        case "email.delivered":
            return Status.DELIVERED
        case "email.delivery_delayed":
            return Status.DELAYED
        case "email.bounced":
            if detail.get("type") == PERMANENT:
                return Status.BOUNCED
            return Status.DELAYED
        case "email.complained":
            return Status.COMPLAINED
        case "email.failed":
            return Status.FAILED
        case "email.suppressed":
            return Status.PROVIDER_SUPPRESSED
    return None  # sent, scheduled, opened, clicked: recorded only


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def route(svix_id: str, payload: dict[str, Any]) -> bool:
    """Apply the event in the schema its ``schema`` tag names; ``False``
    when it was dropped or already recorded.

    A store's own endpoint (the task runs in that store's schema) speaks only
    for that store: a tag naming another schema is dropped, so one store's
    secret can never write into another's data. The platform's endpoint (the
    task runs in ``public``) routes by the tag, to ``public`` or to a store
    that exists.
    """
    tags = (payload.get("data") or {}).get("tags") or {}
    schema = tags.get(SCHEMA_TAG)
    here = connection.schema_name
    if here != get_public_schema_name():
        if schema != here:
            logger.warning(
                "Email event dropped: a store's endpoint received an event "
                "tagged for another schema",
                extra={"endpoint_schema": here},
            )
            return False
        return process(svix_id, payload)
    if schema == here:
        return process(svix_id, payload)
    if (
        not isinstance(schema, str)
        or not Tenant.objects.filter(schema_name=schema).exists()
    ):
        logger.warning("Email event dropped: its store does not exist")
        return False
    with schema_context(schema):
        return process(svix_id, payload)


def process(svix_id: str, payload: dict[str, Any]) -> bool:
    """Record the event and move its row; ``False`` for a duplicate.

    Raises :class:`EmailLogNotFound` when no row matches (yet).
    """
    kind = str(payload.get("type", ""))
    data = payload.get("data") or {}
    tags = data.get("tags") or {}
    log_uuid = _uuid_or_none(tags.get(LOG_TAG))
    email_id = data.get("email_id")
    if log_uuid is None or not email_id:
        raise EmailLogNotFound(kind)
    log = EmailLog.objects.filter(
        uuid=log_uuid, provider_message_id=email_id
    ).first()
    if log is None:
        raise EmailLogNotFound(kind)
    detail = _detail(kind, payload)
    occurred_at = parse_datetime(payload["created_at"])
    if occurred_at is None:
        raise ValueError("An email event's time does not parse")
    try:
        with transaction.atomic():
            EmailEvent.objects.create(
                log=log,
                provider_event_id=svix_id,
                type=kind,
                occurred_at=occurred_at,
                detail=detail,
            )
    except IntegrityError:
        return False  # the same delivery, retried by the provider
    _move(log, kind, detail, occurred_at)
    return True


def _move(
    log: EmailLog, kind: str, detail: dict[str, str], occurred_at: datetime
) -> None:
    fields = ["last_event_at", "updated_at"]
    log.last_event_at = max(occurred_at, log.last_event_at or occurred_at)
    target = _target_status(kind, detail)
    if target is not None and RANK[target] > RANK[Status(log.status)]:
        log.status = target
        fields.append("status")
        if target is Status.FAILED and detail.get("reason"):
            log.error = f"provider: {detail['reason']}"
            fields.append("error")
    log.save(update_fields=fields)
    _suppress(log, kind, detail)


def _suppress(log: EmailLog, kind: str, detail: dict[str, str]) -> None:
    reason, scope = suppression.Reason, suppression.Scope
    if kind == "email.bounced" and detail.get("type") == PERMANENT:
        suppression.suppress(log, reason=reason.HARD_BOUNCE, scope=scope.ALL)
    elif kind == "email.complained":
        suppression.suppress(
            log, reason=reason.COMPLAINT, scope=scope.MARKETING
        )
        if log.recipient_hash:
            optout.opt_out_hashed(
                log.recipient_hash,
                EVERY_MARKETING_TYPE,
                source=EmailOptOut.Source.COMPLAINT,
            )
    elif kind == "email.suppressed":
        suppression.suppress(log, reason=reason.PROVIDER, scope=scope.ALL)
