"""What the email log says of the email that tells a guest of their consent
(``cart.consent_notice``).

A delivery's id is made of the address's hash, the reminder steps the email
counted and a number. So its row, and which steps it promised, are found again
from the visit alone, and nothing is kept for it. The visit says that the email
was sent; only the log hears from the provider what became of it.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from django import db
from django.conf import settings
from django.db.models import QuerySet

from cart.models import CheckoutVisit
from cart.reminder_switch import NOTICE_EMAIL
from emails.models import EmailLog
from emails.status import NOT_SENT, Status

_DELIVERIES = uuid.uuid5(
    uuid.NAMESPACE_URL, "grooveshop:reminder-consent-notice"
)
#: The log's word on a message that reached its owner, as far as is known:
#: over SMTP nothing says more than that it was taken.
REACHED = frozenset({Status.SENT, Status.DELIVERED})


def notices_to(address_hash: str) -> QuerySet[EmailLog]:
    return EmailLog.objects.filter(
        type_key=NOTICE_EMAIL, recipient_hash=address_hash, is_test=False
    )


def _deliveries(
    visit: CheckoutVisit, steps: Sequence[int]
) -> dict[uuid.UUID, EmailLog | None]:
    """The deliveries that tell the address of *visit* of *steps*, in the order
    of their numbers, each with its row.

    The retention can delete a row before one of a higher number. It deletes
    no more of them in a few days than the address may get in thirty, so this
    looks as many numbers past the rows there are; the last is always free."""
    rows = {row.uuid: row for row in notices_to(visit.address_hash)}
    said = f"{db.connection.schema_name}|{visit.address_hash}|{list(steps)}"
    numbers = range(
        len(rows) + settings.CHECKOUT_REMINDER_NOTICES_PER_ADDRESS + 1
    )
    ids = [uuid.uuid5(_DELIVERIES, f"{said}|{number}") for number in numbers]
    return {delivery: rows.get(delivery) for delivery in ids}


def delivery_for(
    visit: CheckoutVisit, steps: Sequence[int], since: datetime, now: datetime
) -> tuple[uuid.UUID, datetime | None]:
    """The delivery that tells the address of *visit* of *steps*, and when one
    reached it, if it did lately enough to count for a new tick
    (``CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS``, and after *since*).

    An email of other steps promised something else, and does not count. One
    the provider still tries to deliver counts for the visit it was made for
    (its steps are written), never for a new tick.

    A number is used again only for an attempt the provider never took. For one
    it took and then failed to deliver it may answer that it has the message,
    which reads as sent.
    """
    counts = REACHED | {Status.DELAYED} if visit.told_hours else REACHED
    since = max(
        since,
        now - timedelta(days=settings.CHECKOUT_REMINDER_NOTICE_COUNTS_DAYS),
    )
    deliveries = _deliveries(visit, steps)
    for delivery, row in deliveries.items():
        if row is None or row.sent_at is None or row.status not in counts:
            continue
        if row.sent_at > since:
            return delivery, row.sent_at
    return next(
        delivery
        for delivery, row in deliveries.items()
        if row is None or (row.status in NOT_SENT and row.sent_at is None)
    ), None


def status_of(visit: CheckoutVisit) -> Status | None:
    """What became of the email *visit* was told by, or ``None`` when the log
    no longer holds it: the first one sent from ``informed_at`` on, which is
    its own time or the start of the run that sent it."""
    informed_at = visit.informed_at
    if informed_at is None:
        return None
    sent = [
        (row.sent_at, row.status)
        for row in _deliveries(visit, visit.told_hours).values()
        if row is not None
        and row.sent_at is not None
        and row.sent_at >= informed_at
    ]
    return Status(min(sent)[1]) if sent else None
