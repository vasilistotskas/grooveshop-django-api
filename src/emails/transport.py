"""The only module that builds a message and hands it to a mail transport.

Everything else produces text and an envelope; this sends it, through the
one transport ``settings.EMAIL_TRANSPORT`` names:

* ``smtp``: Django's default mailer, which is
  ``core.mail.DemoRecipientSuppressingBackend`` over the ``relay`` mailer
  (``settings.MAILERS``, built from the ``EMAIL_*`` environment
  variables). SMTP returns no message id (staging's Mailpit).
* ``resend``: Resend's HTTP API (``emails.resend``), which returns one.

A failure (SMTP or HTTP) propagates, so the calling task's own
``autoretry_for=MAIL_TRANSIENT_ERRORS`` still applies. A demo store's own
mailboxes are dropped on both transports.

No failure that leaves here holds an address: it reaches the task's
failure log (``MonitoredTask.on_failure``), the stored failure row
(``django_celery_results``) and every caller's own log line. Resend's
``HTTPError`` is worded by ``emails.resend`` (``_failure_text``); its
connection errors and timeouts keep ``requests``' own text, which names the
host and URL and never the body. An SMTP server's reply can quote the
recipient, and ``SMTPRecipientsRefused`` is keyed by it, so
:func:`_without_addresses` raises the same ``smtplib`` class again with each
code kept (``core.retry`` decides a retry by them, and
``is_recipient_refused`` by the class), the recipients masked and the
server's text left out. Django's backend refuses an address or header it
cannot put on the wire with a ``ValueError`` that can quote it
(``EmailBackend.prep_address``); that one is raised again without the text.
"""

from __future__ import annotations

import base64
import smtplib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import connection

from core.mail import without_demo_mailboxes
from emails import log as email_log
from emails import resend
from emails.models import EmailProvider
from emails.render import RenderedEmail


@dataclass(frozen=True, slots=True)
class Attachment:
    """A file that travels with the message.

    The bytes stay out of the ``repr``, so no log line or traceback that
    prints the object carries a customer's document.
    """

    filename: str
    content: bytes = field(repr=False)
    mimetype: str


@dataclass(frozen=True, slots=True)
class Receipt:
    """What the transport knows of a message it handed on."""

    provider: EmailProvider
    #: The provider's id for the message. SMTP returns none, and nothing is
    #: sent (so there is none) when every recipient was a demo mailbox.
    message_id: str | None = None


@dataclass(frozen=True, slots=True)
class Message:
    """One recipient's mail, built and ready to be sent."""

    rendered: RenderedEmail
    from_email: str
    to: str
    reply_to: Sequence[str]
    headers: Mapping[str, str]


def batch_limit() -> int:
    """How many messages one request of :func:`deliver_batch` takes."""
    return (
        resend.MAX_BATCH
        if EmailProvider(settings.EMAIL_TRANSPORT) is EmailProvider.RESEND
        else 1
    )


def recognises_repeats() -> bool:
    """Whether a request sent again under its key sends nobody a second
    mail. SMTP has no such key."""
    return EmailProvider(settings.EMAIL_TRANSPORT) is EmailProvider.RESEND


def deliver_batch(
    messages: Mapping[uuid.UUID, Message], *, key: str
) -> dict[uuid.UUID, Receipt] | None:
    """Send up to :func:`batch_limit` messages in one request, each named by
    its ``EmailLog.uuid``, and return a receipt for each. *key* is the
    request's idempotency key; None when a request under it was accepted
    before, so this one sent nothing."""
    if EmailProvider(settings.EMAIL_TRANSPORT) is not EmailProvider.RESEND:
        return {
            ref: _deliver_smtp(
                message.rendered,
                from_email=message.from_email,
                to=[message.to],
                reply_to=message.reply_to,
                headers=message.headers,
                attachments=(),
            )
            for ref, message in messages.items()
        }
    payloads = {
        ref: _resend_payload(
            message.rendered,
            from_email=message.from_email,
            to=recipients,
            reply_to=message.reply_to,
            headers=message.headers,
            attachments=(),
            message_ref=ref,
        )
        for ref, message in messages.items()
        if (recipients := without_demo_mailboxes([message.to]))
    }
    ids: dict[uuid.UUID, str] = {}
    if payloads:
        answered = resend.send_batch(list(payloads.values()), key=key)
        if answered is None:
            return None
        ids = dict(zip(payloads, answered, strict=True))
    return {
        ref: Receipt(provider=EmailProvider.RESEND, message_id=ids.get(ref))
        for ref in messages
    }


def deliver(
    rendered: RenderedEmail,
    *,
    from_email: str,
    to: Sequence[str],
    reply_to: Sequence[str],
    headers: Mapping[str, str],
    attachments: Sequence[Attachment] = (),
    message_ref: uuid.UUID,
) -> Receipt:
    """Send one message. *message_ref* is the ``EmailLog.uuid``: the
    idempotency key and hidden tag of a Resend request."""
    transport = EmailProvider(settings.EMAIL_TRANSPORT)
    if transport is EmailProvider.RESEND:
        return _deliver_resend(
            rendered,
            from_email=from_email,
            to=to,
            reply_to=reply_to,
            headers=headers,
            attachments=attachments,
            message_ref=message_ref,
        )
    return _deliver_smtp(
        rendered,
        from_email=from_email,
        to=to,
        reply_to=reply_to,
        headers=headers,
        attachments=attachments,
    )


def _deliver_smtp(
    rendered: RenderedEmail,
    *,
    from_email: str,
    to: Sequence[str],
    reply_to: Sequence[str],
    headers: Mapping[str, str],
    attachments: Sequence[Attachment],
) -> Receipt:
    message = EmailMultiAlternatives(
        subject=rendered.subject,
        body=rendered.text,
        from_email=from_email,
        to=list(to),
        reply_to=list(reply_to),
        headers=dict(headers),
    )
    message.attach_alternative(rendered.html, "text/html")
    for attachment in attachments:
        message.attach(
            attachment.filename, attachment.content, attachment.mimetype
        )
    try:
        message.send()
    except smtplib.SMTPException as error:
        raise _without_addresses(error) from None
    except ValueError:
        raise ValueError(
            "The mail backend refused the message: an address or a header "
            "value is invalid"
        ) from None
    return Receipt(provider=EmailProvider.SMTP)


def _without_addresses(error: smtplib.SMTPException) -> smtplib.SMTPException:
    """*error* as the same ``smtplib`` class with every code it carries and
    no address: a refused recipient or sender is masked
    (``email_log.mask_address``) and a server's reply, which can quote one,
    is dropped. Every other ``smtplib`` exception is raised again as its own
    class with its class name as the text: the library writes a server's
    reply into some of them too (``SMTP.auth`` past its challenge limit
    quotes the last one in a plain ``SMTPException``), and the class alone
    decides a retry (``core.retry``)."""
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return smtplib.SMTPRecipientsRefused(
            {
                email_log.mask_address(address): (code, b"")
                for address, (code, _reply) in error.recipients.items()
            }
        )
    if isinstance(error, smtplib.SMTPSenderRefused):
        return smtplib.SMTPSenderRefused(
            error.smtp_code, b"", email_log.mask_address(str(error.sender))
        )
    if isinstance(error, smtplib.SMTPResponseException):
        return type(error)(error.smtp_code, b"")
    return type(error)(type(error).__name__)


def _deliver_resend(
    rendered: RenderedEmail,
    *,
    from_email: str,
    to: Sequence[str],
    reply_to: Sequence[str],
    headers: Mapping[str, str],
    attachments: Sequence[Attachment],
    message_ref: uuid.UUID,
) -> Receipt:
    recipients = without_demo_mailboxes(to)
    if not recipients:
        return Receipt(provider=EmailProvider.RESEND)
    payload = _resend_payload(
        rendered,
        from_email=from_email,
        to=recipients,
        reply_to=reply_to,
        headers=headers,
        attachments=attachments,
        message_ref=message_ref,
    )
    return Receipt(
        provider=EmailProvider.RESEND,
        message_id=resend.send(payload, message_ref=message_ref),
    )


def _resend_payload(
    rendered: RenderedEmail,
    *,
    from_email: str,
    to: Sequence[str],
    reply_to: Sequence[str],
    headers: Mapping[str, str],
    attachments: Sequence[Attachment],
    message_ref: uuid.UUID,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "from": from_email,
        "to": list(to),
        "subject": rendered.subject,
        "html": rendered.html,
        "text": rendered.text,
        "tags": [
            {"name": resend.SCHEMA_TAG, "value": connection.schema_name},
            {"name": resend.LOG_TAG, "value": str(message_ref)},
        ],
    }
    if reply_to:
        payload["reply_to"] = list(reply_to)
    if headers:
        payload["headers"] = dict(headers)
    if attachments:
        payload["attachments"] = [
            {
                "filename": attachment.filename,
                "content": base64.b64encode(attachment.content).decode(),
                "content_type": attachment.mimetype,
            }
            for attachment in attachments
        ]
    return payload
