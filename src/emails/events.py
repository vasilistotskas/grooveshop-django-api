"""Applying one verified provider event to its ``EmailLog`` row.

``process`` is what ``emails.tasks.process_provider_event`` runs, in the
schema the event belongs to. The event finds its row by BOTH the ``log`` tag
(our uuid) and ``data.email_id`` (the provider's id), so a valid event can
never update another row, and it is recorded once per ``svix-id``.

The status only moves forward (``RANK``): events arrive out of order, and a
late ``delayed`` must not undo ``delivered``.

The endpoint that verified an event names the provider's team it speaks for
(``endpoint_team``): a store's own endpoint its own team, the platform's
endpoint the platform's team, which sends for ``public`` and every store
without a sender of its own. A suppression records that team, and only a
removal by the same team lifts it.

``suppression.removed`` is about an address, not a message: it carries no
tags, and clears that team's holds of the address (``removed``). The
receiver queues it as its own task with the address's hash
(``removal_of``), never through ``route``.
"""

from __future__ import annotations

import logging
import re
import uuid
from contextlib import nullcontext
from datetime import datetime
from typing import Any

from django import db
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_tenants.utils import get_public_schema_name, schema_context

from emails import optout, suppression
from emails.models import (
    EVERY_MARKETING_TYPE,
    EmailEvent,
    EmailLog,
    EmailOptOut,
    EmailProvider,
    EmailSuppression,
)
from emails.registry import UnknownEmailType, registry
from emails.resend import LOG_TAG, SCHEMA_TAG
from emails.status import Status
from emails.types import EmailType
from tenant.models import Tenant

logger = logging.getLogger(__name__)

#: A fixed token of the provider's (``Permanent``, ``reached_daily_quota``):
#: the only free text of an event that is kept, because a message can quote
#: the address.
_TOKEN = re.compile(r"[A-Za-z_]{1,64}")

PERMANENT = "Permanent"
#: An address taken off the team's suppression list in Resend's dashboard,
#: where the platform's operators remove it
#: (https://resend.com/docs/webhooks/suppressions/removed).
SUPPRESSION_REMOVED = "suppression.removed"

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


class RemovalIncomplete(Exception):
    """A ``suppression.removed`` could not clear the address in some
    schemas (named in the message); the others were cleared. The task
    retries it."""

    def __init__(self, schemas: list[str]) -> None:
        super().__init__(", ".join(schemas))
        self.schemas = schemas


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
    return _moment(value) is not None


def _moment(value: Any) -> datetime | None:
    """*value* as the moment it names, or ``None`` unless it is an ISO 8601
    time with a zone that names a real moment:
    ``parse_datetime`` answers ``None`` for another format (a bare date
    included) and raises ``ValueError`` for a well-formed impossible one
    (``2026-02-31T12:00:00Z``). A time without a zone, a bare date included
    (``parse_datetime`` reads it as midnight), is refused: it would be stored
    as a moment the provider never named."""
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return None
    if parsed is None or not timezone.is_aware(parsed):
        return None
    return parsed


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


def endpoint_team() -> str:
    """The provider's team whose endpoint verified the event being applied:
    the task runs in the schema of the host that received it, ``public``
    for the platform's endpoint and a store's schema for its own."""
    if db.connection.schema_name == get_public_schema_name():
        return suppression.Team.PLATFORM
    return suppression.Team.OWN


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
    here = db.connection.schema_name
    team = endpoint_team()
    if here != get_public_schema_name():
        if schema != here:
            logger.warning(
                "Email event dropped: a store's endpoint received an event "
                "tagged for another schema",
                extra={"endpoint_schema": here},
            )
            return False
        return process(svix_id, payload, team=team)
    if schema == here:
        return process(svix_id, payload, team=team)
    if (
        not isinstance(schema, str)
        or not Tenant.objects.filter(schema_name=schema).exists()
    ):
        logger.warning("Email event dropped: its store does not exist")
        return False
    with schema_context(schema):
        return process(svix_id, payload, team=team)


def removal_of(payload: dict[str, Any]) -> tuple[str, str] | None:
    """``(address hash, time)`` of a ``suppression.removed`` event, the
    only parts of it :func:`removed` needs, or ``None`` when it names no
    address or no time with a zone (:func:`_moment`) and is dropped, a
    malformed one too (a ``data`` that is not an object). The receiver
    queues these, never the address: a task's arguments reach its failure
    log and stored row."""
    data = payload.get("data")
    address = data.get("email") if isinstance(data, dict) else None
    removed_at = _moment(payload.get("created_at"))
    if not isinstance(address, str) or not address or removed_at is None:
        logger.warning("Suppression removal dropped: no address or no time")
        return None
    return optout.address_hash(address), removed_at.isoformat()


def removed(key: str, removed_at: datetime) -> None:
    """Lift the holds of the address (by its hash, *key*) that the
    endpoint's team (:func:`endpoint_team`) removed from its list at
    *removed_at*.

    The team is the endpoint's, fixed when the event was verified, never
    worked out again from which stores send through it now. A store's own
    team's rows are in that store alone; the platform's team's can be in
    ``public`` and in any store (one that has its own sender now keeps the
    rows the platform's team wrote before), so every schema is cleared of
    that team's rows, and of the rows of unknown team written before it
    (``_clear``). A row whose hold is newer than the removal (the
    address bounced again, a store's test among them) is kept, so a late
    or retried delivery of the event cannot undo it, and the removal's time
    is kept (``suppression.record_removal``) so an older suppression event
    delivered after it cannot suppress the address again.

    It runs under the address's lock (``suppression.lock``). The removal's
    time and each schema are written in their own savepoints, so a
    database error in one is logged (the schema and the error's class) and
    the others are still written; then :class:`RemovalIncomplete` names
    those that failed, for the task to retry. A retry writes everything
    again, which is safe: the writes are the same.
    """
    team = endpoint_team()
    here = db.connection.schema_name
    schemas = (
        suppression.every_schema()
        if team == suppression.Team.PLATFORM
        else [here]
    )
    failed = []
    with suppression.lock(key):
        try:
            with transaction.atomic():
                suppression.record_removal(key, team, removed_at)
        except DatabaseError as error:
            logger.error(
                "Suppression removal time not kept in schema %s: %s",
                here,
                type(error).__name__,
            )
            failed.append(here)
        for schema in schemas:
            try:
                with schema_context(schema), transaction.atomic():
                    _clear(key, team, removed_at)
            except DatabaseError as error:
                logger.error(
                    "Suppression removal not applied in schema %s: %s",
                    schema,
                    type(error).__name__,
                )
                failed.append(schema)
    if failed:
        raise RemovalIncomplete(failed)


def _clear(address_hash: str, team: str, removed_at: datetime) -> None:
    """Delete *team*'s holds of the address made before *removed_at*, and
    those of unknown team written before it. An unknown team's hold came
    from the provider before holds had teams and keeps only when it was
    written (``created_at``), so a removal there by either team is the best
    evidence there is: a team that still holds the address reports it again
    on the next send. A hold no provider holds (``Team.NONE``) is left."""
    EmailSuppression.objects.filter(
        Q(team=team, held_since__lt=removed_at)
        | Q(team="", created_at__lt=removed_at),
        address_hash=address_hash,
    ).delete()


def process(svix_id: str, payload: dict[str, Any], *, team: str) -> bool:
    """Record the event and apply it to its row, in one transaction;
    ``False`` for a duplicate. A suppression it writes is *team*'s hold
    (:func:`endpoint_team`).

    The address's lock (``suppression.lock``) is taken first, before any
    row is written or locked, so the event's record and its effects (the
    status, the suppression, a complaint's opt-out) commit together or not
    at all: a lock wait that runs out (``LockWaitRanOut``, a transient
    database error the task retries) or any other failure leaves no record,
    and the retry applies the event in full.

    Raises :class:`EmailLogNotFound` when no row matches (yet).
    """
    kind = str(payload.get("type", ""))
    data = payload.get("data") or {}
    tags = data.get("tags") or {}
    log_uuid = _uuid_or_none(tags.get(LOG_TAG))
    email_id = data.get("email_id")
    if log_uuid is None or not email_id:
        raise EmailLogNotFound(kind)
    # A row with no id was accepted by an attempt whose answer was lost: the
    # event brings the id.
    log = EmailLog.objects.filter(
        Q(provider_message_id=email_id) | Q(provider_message_id__isnull=True),
        uuid=log_uuid,
    ).first()
    if log is None or not (log.provider_message_id or _may_have_left(log)):
        raise EmailLogNotFound(kind)
    detail = _detail(kind, payload)
    occurred_at = parse_datetime(payload["created_at"])
    if occurred_at is None:
        raise ValueError("An email event's time does not parse")
    address_lock = (
        suppression.lock(log.recipient_hash)
        if log.recipient_hash
        else nullcontext()
    )
    with address_lock, transaction.atomic():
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
        # Nobody read this mail's answer (yet), so the event also says that
        # the provider has it, and about when it took it.
        EmailLog.objects.filter(
            pk=log.pk, provider_message_id__isnull=True
        ).update(
            provider_message_id=email_id,
            provider=EmailProvider.RESEND,
            sent_at=Coalesce("sent_at", Value(occurred_at)),
        )
        # Read again under the lock: another event of this message may have
        # moved it since.
        log.refresh_from_db()
        _move(log, kind, detail, occurred_at)
        _suppress(log, kind, detail, team=team, occurred_at=occurred_at)
        _tell_type(log, _target_status(kind, detail))
    return True


def _type_of(log: EmailLog) -> EmailType | None:
    """The mail's type; None for one that no longer exists."""
    try:
        return registry.get(log.type_key)
    except UnknownEmailType:
        return None


def _may_have_left(log: EmailLog) -> bool:
    """Whether the provider can have the mail of a row without its id: one
    taken by an attempt whose answer was lost (``SENT``,
    ``emails.resend.send``), or a ``QUEUED`` one whose type says so
    (``EmailType.may_have_left``). Any other ``QUEUED`` row is still being
    sent: its status is yet to be written."""
    if log.status == Status.SENT:
        return True
    email_type = _type_of(log)
    return (
        log.status == Status.QUEUED
        and email_type is not None
        and email_type.may_have_left is not None
        and email_type.may_have_left(log)
    )


def _tell_type(log: EmailLog, reported: Status | None) -> None:
    """Let the mail's type apply a delivery (``EmailType.on_delivered``), or
    a permanent bounce, an address on the provider's own list, a mail the
    provider could not send or a complaint (``EmailType.on_refusal``), to its
    own rows."""
    if reported not in (
        Status.DELIVERED,
        Status.BOUNCED,
        Status.PROVIDER_SUPPRESSED,
        Status.FAILED,
        Status.COMPLAINED,
    ):
        return
    email_type = _type_of(log)
    if email_type is None:
        return
    if reported == Status.DELIVERED:
        if email_type.on_delivered is not None:
            email_type.on_delivered(log)
    elif email_type.on_refusal is not None:
        email_type.on_refusal(log, reported)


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


def _suppress(
    log: EmailLog,
    kind: str,
    detail: dict[str, str],
    *,
    team: str,
    occurred_at: datetime,
) -> None:
    reason, scope = suppression.Reason, suppression.Scope
    hold = {"team": team, "occurred_at": occurred_at}
    if kind == "email.bounced" and detail.get("type") == PERMANENT:
        suppression.suppress(
            log, reason=reason.HARD_BOUNCE, scope=scope.ALL, **hold
        )
    elif kind == "email.complained":
        suppression.suppress(
            log, reason=reason.COMPLAINT, scope=scope.MARKETING, **hold
        )
        if log.recipient_hash:
            optout.opt_out_hashed(
                log.recipient_hash,
                EVERY_MARKETING_TYPE,
                source=EmailOptOut.Source.COMPLAINT,
            )
    elif kind == "email.suppressed":
        suppression.suppress(
            log, reason=reason.PROVIDER, scope=scope.ALL, **hold
        )
