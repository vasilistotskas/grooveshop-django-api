"""Shared constants and helpers of the store-inbox tests
(``tests/integration/emails/store_inboxes/``, django#1130)."""

from __future__ import annotations

import json
from unittest import mock

import requests
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from emails import optout
from emails.models import EmailLog, EmailSuppression
from emails.recipients import Recipient
from emails.registry import registry
from emails.send import Status, send_email
from emails.types import RenderEnv
from tests.integration.emails.conftest import STORE_INBOX

OWNER_ACCOUNT = "boss@owner.test"
SECOND_OWNER = "partner@owner.test"
SHOPPER = "customer@example.test"
PLATFORM_OPERATOR = "ops@platform.test"
#: The team an event's endpoint speaks for (``events.endpoint_team``).
TEAM = EmailSuppression.Team.PLATFORM
STAFF_ALERT = "ops.builder_schedule_failed"
PLATFORM_KEY = "re_platform_key"
RESEND_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
INBOX_MASKED = "o***@s***.test"
NOTICE_SUBJECT = (
    "[Acme Gadgets] Your store's alerts are not reaching o***@s***.test"
)


def resend_answer(
    status: int, body: dict | bytes | None = None
) -> requests.Response:
    """An answer of Resend's: *body* as JSON, or as it is when bytes (a
    page that is not Resend's)."""
    response = requests.Response()
    response.status_code = status
    response._content = (
        body
        if isinstance(body, bytes)
        else json.dumps(body if body is not None else {}).encode()
    )
    return response


def hold_now() -> dict[str, object]:
    """A suppression event of :data:`TEAM`'s, happening now: each call is
    later than the one before."""
    return {"team": TEAM, "occurred_at": timezone.now()}


def alert_log(address: str = STORE_INBOX, key: str = STAFF_ALERT) -> EmailLog:
    return EmailLog.objects.create(
        type_key=key,
        status=Status.SENT,
        provider="resend",
        provider_message_id=RESEND_ID,
        recipient_hash=optout.address_hash(address),
        recipient_masked="o***@s***.test",
    )


def provider_event(log: EmailLog, kind: str, schema: str, **data) -> dict:
    return {
        "type": kind,
        "created_at": "2026-11-02T10:00:00.000Z",
        "data": {
            "email_id": log.provider_message_id,
            "tags": {"schema": schema, "log": str(log.uuid)},
            **data,
        },
    }


def suppressed_row(
    address: str = STORE_INBOX,
    *,
    scope=EmailSuppression.Scope.ALL,
    team: str = TEAM,
) -> EmailSuppression:
    """A row as an event of *team*'s writes it, held from now."""
    return EmailSuppression.objects.create(
        address_hash=optout.address_hash(address),
        recipient_masked=INBOX_MASKED,
        reason=EmailSuppression.Reason.PROVIDER,
        scope=scope,
        team=team,
        held_since=timezone.now(),
    )


def unknown_hold(scope=EmailSuppression.Scope.ALL) -> EmailSuppression:
    """A hold written before holds had teams: its team unknown (``""``)
    and its time not kept, only when the row was written (``created_at``)."""
    return EmailSuppression.objects.create(
        address_hash=optout.address_hash(STORE_INBOX),
        recipient_masked=INBOX_MASKED,
        reason=EmailSuppression.Reason.PROVIDER,
        scope=scope,
        team="",
        held_since=None,
    )


def notices() -> list[mail.EmailMessage]:
    """The owners' notices sent."""
    return [m for m in mail.outbox if m.subject == NOTICE_SUBJECT]


def fails_for(address: str, error: Exception, *, times: int):
    """Sending to *address* raises *error* the first *times* times; every
    other message is sent."""
    send = EmailMultiAlternatives.send
    left = [times]

    def fail(message, fail_silently=False):
        if message.to == [address] and left[0] > 0:
            left[0] -= 1
            raise error
        return send(message, fail_silently)

    return mock.patch.object(
        EmailMultiAlternatives, "send", autospec=True, side_effect=fail
    )


def platform_notices() -> list[mail.EmailMessage]:
    """The platform operators' notices sent: the only mail to them here,
    in the platform's language."""
    return [m for m in mail.outbox if m.to == [PLATFORM_OPERATOR]]


def send_staff_alert():
    email_type = registry.get(STAFF_ALERT)
    sample = email_type.sample(
        RenderEnv(language="en", recipient=Recipient(STORE_INBOX, "en"))
    )
    return send_email(STAFF_ALERT, sample)
