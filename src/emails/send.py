"""``send_email``: one entry point that owns the whole envelope.

A caller names a type and the object the mail is about; this decides
whether to send (gates, the store's switch, recipients, whether they are
customers when the type needs it, opt-out), renders, builds the headers and
hands the message to ``emails.transport``. The caller keeps its own
idempotency claim and its bookkeeping after the send.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from django.core.cache import cache
from django.utils import translation
from django.utils.translation import gettext

from core.retry import MAIL_TRANSIENT_ERRORS, is_permanent_failure
from emails import (
    customers,
    inboxes,
    log,
    optout,
    sender,
    suppression,
    transport,
)
from emails.headers import build_headers
from emails.models import EmailSwitch
from emails.recipients import Recipient
from emails.registry import registry
from emails.render import owner_schema, render
from emails.status import NOT_SENT, Status
from emails.transport import Attachment, Message
from emails.types import EmailType, Owner, RenderEnv
from tenant.membership import bound_tenant

logger = logging.getLogger(__name__)

SWITCHES_CACHE_KEY = "emails:switches:{generation}"
SWITCHES_CACHE_SECONDS = 3600


class StoreRequired(RuntimeError):
    """A store type was sent with no store bound: it has no schema to
    read its switch, its gates or its sender from, and falling back to the
    platform's would send one store's mail as another's."""


@dataclass(frozen=True, slots=True)
class Delivery:
    """What happened to one recipient of one send."""

    type_key: str
    status: Status
    #: The closed gate's label for ``SKIPPED_FEATURE_OFF``, else empty.
    reason: str = ""
    recipient: Recipient | None = None
    #: The subject that went out, for ``SENT``: the one thing a customer
    #: quotes back, so a caller's log and order note can carry it.
    subject: str = ""
    #: The uuid of its ``EmailLog`` row, which goes on to say what the
    #: provider reports of it.
    log: uuid.UUID | None = None


def was_sent(deliveries: Sequence[Delivery]) -> bool:
    """Whether at least one recipient was sent the mail."""
    return any(each.status is Status.SENT for each in deliveries)


def switched_off_keys() -> frozenset[str]:
    """The types the bound store turned off, cached per cache generation
    (``EmailSwitch`` writes move it). The platform schema has no store to
    carry a generation, so it reads straight through."""
    tenant = bound_tenant()
    if tenant is None:
        return frozenset(EmailSwitch.objects.values_list("type_key", flat=True))
    key = SWITCHES_CACHE_KEY.format(generation=tenant.cache_generation)
    keys = cache.get(key)
    if keys is None:
        keys = frozenset(EmailSwitch.objects.values_list("type_key", flat=True))
        cache.set(key, keys, SWITCHES_CACHE_SECONDS)
    return keys


def is_type_on(type_key: str) -> bool:
    """Whether the bound store sends the mails of *type_key* at all: every
    gate of the type is open and the store did not switch it off."""
    email_type = registry.get(type_key)
    return (
        all(gate.is_open() for gate in email_type.gates)
        and type_key not in switched_off_keys()
    )


def send_email(
    type_key: str,
    obj: Any,
    *,
    recipient: Recipient | None = None,
    attachments: Sequence[Attachment] = (),
    ref: uuid.UUID | None = None,
    again: bool = False,
) -> list[Delivery]:
    """Send the email of type *type_key* about *obj*.

    *recipient* overrides the type's own resolver (allauth names its
    address itself). *attachments* go to every recipient. Returns one
    :class:`Delivery` per recipient, or a single skip when the type is off
    or has nobody to write to; a recipient the store may not write to
    without consent is none (``emails.customers``). A transport failure is
    logged and re-raised.

    *ref* names the delivery of a mail to one recipient that another run of
    the caller may attempt again, under another task id
    (``emails.log.delivering``).

    *again*: staff asked for a mail that was due before, and its body says so
    (``RenderEnv.again``). It changes nothing of whether it is sent.
    """
    email_type = registry.get(type_key)
    if email_type.owner is Owner.STORE and bound_tenant() is None:
        raise StoreRequired(type_key)
    with owner_schema(email_type):
        return _send(email_type, obj, recipient, attachments, ref, again=again)


def _send(
    email_type: EmailType,
    obj: Any,
    recipient: Recipient | None,
    attachments: Sequence[Attachment],
    ref: uuid.UUID | None,
    *,
    again: bool,
) -> list[Delivery]:
    """Each recipient's :class:`Delivery`, every recipient tried.

    One recipient's failure (logged and on its ``EmailLog`` row by
    :func:`deliver_to`) never keeps the mail from the next: the failures are
    raised once every recipient was tried. The first one a mail task
    retries (``core.retry.MAIL_TRANSIENT_ERRORS``, not permanent) is raised
    over the others, so the task retries it and its copy sends only to
    those not sent yet (``emails.log.delivering``); with none, the first
    failure. A single recipient's failure is raised as it was.
    """
    closed = next((g for g in email_type.gates if not g.is_open()), None)
    if closed is not None:
        return [
            _skip(email_type, Status.SKIPPED_FEATURE_OFF, str(closed.label))
        ]
    if email_type.switchable and email_type.key in switched_off_keys():
        return [_skip(email_type, Status.SKIPPED_SWITCHED_OFF)]
    recipients = customers.recipients_of(
        email_type,
        [recipient] if recipient else email_type.recipients(obj),
    )
    if not recipients:
        return [_skip(email_type, Status.SKIPPED_NO_RECIPIENT)]
    if ref is not None and len(recipients) > 1:
        raise ValueError(
            f"One delivery ref cannot name {len(recipients)} emails."
        )
    deliveries: list[Delivery] = []
    failures: list[Exception] = []
    for each in recipients:
        try:
            deliveries.append(
                _send_to(email_type, obj, each, attachments, ref, again=again)
            )
        except Exception as error:
            failures.append(error)
    if failures:
        raise next(
            (
                error
                for error in failures
                if isinstance(error, MAIL_TRANSIENT_ERRORS)
                and not is_permanent_failure(error)
            ),
            failures[0],
        )
    return deliveries


def _send_to(
    email_type: EmailType,
    obj: Any,
    recipient: Recipient,
    attachments: Sequence[Attachment],
    ref: uuid.UUID | None,
    *,
    again: bool,
) -> Delivery:
    if optout.is_declined_by(recipient, email_type):
        return _skip(email_type, Status.SKIPPED_OPTED_OUT, recipient=recipient)
    blocked_by = suppression.blocking(recipient.address, email_type)
    if blocked_by is not None:
        if not email_type.opt_out_applies:
            # A required mail (a receipt, a security code) is never silently
            # lost: the row says so and the log line is a warning.
            logger.warning(
                "Required email %s not sent: the address is suppressed",
                email_type.key,
                extra={"email_type": email_type.key},
            )
        skipped = _skip(
            email_type, Status.SKIPPED_SUPPRESSED, recipient=recipient
        )
        if email_type.to_store_inboxes:
            # The store's own alerts are being lost: tell the store.
            inboxes.report(blocked_by)
        return skipped
    return deliver_to(
        email_type, obj, recipient, attachments, ref=ref, again=again
    )


def _require_subscription(email_type: EmailType, recipient: Recipient) -> None:
    """A ``by_topic`` mail whose recipient names no subscription is refused:
    its unsubscribe would end nothing."""
    if email_type.by_topic and recipient.subscription is None:
        raise ValueError(
            f"Email type {email_type.key!r} is sent by topic: its recipient "
            "must name the subscription it is sent for."
        )


def build_message(
    email_type: EmailType,
    obj: Any,
    recipient: Recipient,
    attachments: Sequence[Attachment] = (),
    *,
    again: bool = False,
) -> Message:
    """One recipient's mail, rendered in their language, with its sender and
    headers."""
    return Message(
        rendered=render(
            email_type,
            obj,
            RenderEnv(
                language=recipient.language,
                recipient=recipient,
                attachments=attachments,
                again=again,
            ),
        ),
        from_email=sender.from_address_of(email_type),
        to=recipient.address,
        reply_to=sender.reply_to(email_type, obj),
        headers=build_headers(email_type, recipient),
    )


def send_batch(
    email_type: EmailType,
    messages: Mapping[uuid.UUID, tuple[Recipient, Message]],
    *,
    key: str,
) -> bool:
    """Send the built *messages* of many recipients in one request: for a
    list what :func:`deliver_to` does for one, after whoever calls it has
    asked every recipient's consent. Each is named by the uuid of its
    ``EmailLog`` row. False when a request under *key* was accepted before,
    so nothing was sent now.

    A failure is raised with the rows left ``QUEUED``: what became of the
    request is the caller's to say (``newsletter.delivery``).
    """
    entries = {}
    for ref, (recipient, message) in messages.items():
        _require_subscription(email_type, recipient)
        entries[ref] = log.claim(
            email_type.key, recipient, message.rendered.subject, ref=ref
        )
    receipts = transport.deliver_batch(
        {ref: message for ref, (_recipient, message) in messages.items()},
        key=key,
    )
    if receipts is None:
        return False
    for ref, entry in entries.items():
        log.mark_sent(
            entry,
            provider=receipts[ref].provider,
            message_id=receipts[ref].message_id,
        )
    logger.info(
        "Email %s sent in a batch",
        email_type.key,
        extra={"email_type": email_type.key, "count": len(entries)},
    )
    return True


def deliver_to(
    email_type: EmailType,
    obj: Any,
    recipient: Recipient,
    attachments: Sequence[Attachment] = (),
    *,
    test_by: Any = None,
    ref: uuid.UUID | None = None,
    again: bool = False,
) -> Delivery:
    """Render, log and hand one recipient's message to the transport: the
    part of a send after the gates, the switch, the opt-out and the
    suppression list. ``test_by`` (the staff member of the admin's Send
    test) marks the row as a test and prefixes the subject; a test goes
    through the same transport, so it proves the real path. ``ref`` is the
    row's uuid (``emails.log.delivering``), ``again`` as in
    :func:`send_email`.

    A test of a ``by_topic`` mail belongs to no subscription."""
    if test_by is None:
        _require_subscription(email_type, recipient)
    message = build_message(
        email_type, obj, recipient, attachments, again=again
    )
    rendered = message.rendered
    if test_by is not None:
        with translation.override(recipient.language):
            rendered = replace(
                rendered, subject=f"{gettext('[Test]')} {rendered.subject}"
            )
    with log.delivering(
        email_type.key,
        recipient,
        rendered.subject,
        test_by=test_by,
        ref=ref,
    ) as entry:
        if entry.status not in NOT_SENT:
            # Another copy of this task already sent it (a retry after a
            # later recipient failed, a message delivered twice): never send
            # it twice.
            return Delivery(
                email_type.key,
                Status.SENT,
                recipient=recipient,
                subject=rendered.subject,
                log=entry.uuid,
            )
        try:
            receipt = transport.deliver(
                rendered,
                from_email=message.from_email,
                to=[message.to],
                reply_to=message.reply_to,
                headers=message.headers,
                attachments=attachments,
                message_ref=entry.uuid,
            )
        except Exception as error:
            log.mark_failed(entry, error)
            # Class and code only, like the row (``log.describe_failure``),
            # and no traceback: a relay's or provider's text can quote the
            # recipient (``SMTPRecipientsRefused`` lists it).
            logger.warning(
                "Email %s failed: %s",
                email_type.key,
                log.describe_failure(error),
                extra={"email_type": email_type.key},
            )
            raise
        log.mark_sent(
            entry, provider=receipt.provider, message_id=receipt.message_id
        )
    logger.info(
        "Email %s sent",
        email_type.key,
        extra={"email_type": email_type.key, "language": rendered.language},
    )
    return Delivery(
        email_type.key,
        Status.SENT,
        recipient=recipient,
        subject=rendered.subject,
        log=entry.uuid,
    )


def _skip(
    email_type: EmailType,
    status: Status,
    reason: str = "",
    *,
    recipient: Recipient | None = None,
) -> Delivery:
    logger.info(
        "Email %s skipped: %s",
        email_type.key,
        status,
        extra={
            "email_type": email_type.key,
            "status": status,
            "reason": reason,
        },
    )
    row = log.record_skip(email_type.key, status, reason, recipient=recipient)
    return Delivery(email_type.key, status, reason, recipient, log=row)
