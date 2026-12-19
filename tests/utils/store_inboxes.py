"""Shared constants and helpers of the store-inbox tests
(``tests/integration/emails/store_inboxes/``, django#1130)."""

from __future__ import annotations

import json
import re

import requests
from django.core import mail
from django.urls import reverse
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
#: The team an event's endpoint speaks for (``events.endpoint_team``).
TEAM = EmailSuppression.Team.PLATFORM
STAFF_ALERT = "ops.builder_schedule_failed"
PLATFORM_KEY = "re_platform_key"
RESEND_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
INBOX_MASKED = "o***@s***.test"
NOTICE_SUBJECT = (
    "[Acme Gadgets] Your store's alerts are not reaching o***@s***.test"
)
DIALOG = {"_form_submitted": "true"}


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


def notices() -> list[mail.EmailMessage]:
    return [m for m in mail.outbox if m.subject == NOTICE_SUBJECT]


def send_staff_alert():
    email_type = registry.get(STAFF_ALERT)
    sample = email_type.sample(
        RenderEnv(language="en", recipient=Recipient(STORE_INBOX, "en"))
    )
    return send_email(STAFF_ALERT, sample)


def lift_dialog(client, row) -> dict[str, str]:
    """Open "Lift and test" on *row* as staff do, and return what its
    dialog posts: the submit marker and the holds' version it shows."""
    html = client.get(_lift_url(row)).content.decode()
    shown = re.search(r'name="version" value="([0-9a-f]+)"', html)
    assert shown is not None, html
    return {**DIALOG, "version": shown.group(1)}


def lift_via_admin(client, row, dialog: dict[str, str] | None = None):
    """Confirm "Lift and test" on *row*: the *dialog* staff opened, or one
    opened now."""
    return client.post(
        _lift_url(row),
        dialog if dialog is not None else lift_dialog(client, row),
    )


def _lift_url(row) -> str:
    return reverse("admin:emails_emailsuppression_lift_and_test", args=[row.pk])
