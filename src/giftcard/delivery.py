"""What becomes of the email that takes a gift card to its recipient.

An address can be refused in four ways: by the mail server while the card is
sent (SMTP), by the provider that does not accept the request (Resend's 422),
by its later report of a permanent bounce or of an address on its own list, or
by the store's suppression list, which skips the send. All end in
:func:`record_refusal`, which finds the card by the attempt (``delivery_ref``,
the uuid of the attempt's ``EmailLog`` row) and counts each attempt once.

After ``giftcard.managers.MAX_DELIVERY_REFUSALS`` of them the daily sweep
leaves the card alone (``GiftCardQuerySet.due_for_delivery``) and the store's
staff are told. A corrected address or the admin's resend starts the count
again. Gift cards that are off and a mail server that is down are not the
address's fault and are not counted. Nor is a mail the provider took and then
could not send (:func:`record_failure`, its quota for one): the card counts as
not delivered and the sweep goes on trying. Staff are told once here too, when
that failed as many times in a row.
"""

from __future__ import annotations

import logging
import uuid
from enum import StrEnum, auto

from django.db import transaction
from django.utils import timezone

from giftcard.enum import GiftCardSource
from giftcard.managers import MAX_DELIVERY_REFUSALS
from giftcard.models import GiftCard
from tenant import celery as tenant_celery
lazy from giftcard import tasks

logger = logging.getLogger(__name__)


class Refusal(StrEnum):
    """Why the address did not take the card's email."""

    #: The recipient's mail server refused it for good.
    REFUSED = auto()
    #: It is on the suppression list, ours or the provider's.
    SUPPRESSED = auto()
    #: The provider did not accept the request. Its answer does not say
    #: whether over the address.
    REJECTED = auto()
    #: The provider took it and could not send it: no refusal.
    FAILED = auto()


def begin(card: GiftCard) -> uuid.UUID | None:
    """Start an attempt to send *card* and return its uuid, or ``None`` when
    the task's own attempt was refused already (a message delivered again).

    The uuid is made of the task's id and the address, so the copies and
    retries of one task are one attempt, and another task another."""
    ref = (
        tenant_celery.dispatch_key(
            "giftcard.delivery", card.pk, card.recipient_email
        )
        or uuid.uuid4()
    )
    if card.delivery_ref != ref:
        card.delivery_ref = ref
        card.delivery_refused_at = None
        card.save(update_fields=["delivery_ref", "delivery_refused_at"])
    elif card.delivery_refused_at is not None:
        return None
    return ref


def mark_delivered(ref: uuid.UUID) -> bool:
    """The attempt's mail went out. ``False`` when the provider reported its
    refusal meanwhile."""
    return bool(
        GiftCard.objects.filter(
            delivery_ref=ref, delivery_refused_at__isnull=True
        ).update(delivered_at=timezone.now())
    )


def record_refusal(ref: uuid.UUID, refusal: Refusal) -> None:
    """The address refused the attempt *ref*. Staff are told when nothing will
    try again by itself."""
    _end(ref, refusal)


def record_failure(ref: uuid.UUID) -> None:
    """The provider took the attempt *ref* and could not send it."""
    _end(ref, Refusal.FAILED)


def forget(card: GiftCard) -> None:
    """The recipient's address was corrected on *card*, not saved here: what
    the old one refused says nothing of it. An undelivered card starts afresh;
    a delivered one keeps its attempt, whose bounce can still come."""
    card.delivery_refusals = card.delivery_failures = 0
    if card.delivered_at is None:
        card.delivery_ref = card.delivery_refused_at = None


def start_again(card: GiftCard) -> None:
    """Staff send the card once more, whatever became of it before."""
    GiftCard.objects.filter(pk=card.pk).update(
        delivered_at=None,
        delivery_refusals=0,
        delivery_failures=0,
        delivery_ref=None,
        delivery_refused_at=None,
    )


@transaction.atomic
def _end(ref: uuid.UUID, refusal: Refusal) -> None:
    """The attempt *ref* did not deliver its card. Once per attempt: one that
    a newer attempt has replaced, and a mail that is no card's (a test),
    change nothing."""
    card = (
        GiftCard.objects.select_for_update()
        .filter(delivery_ref=ref, delivery_refused_at__isnull=True)
        .first()
    )
    if card is None:
        return
    card.delivered_at = None
    card.delivery_refused_at = timezone.now()
    # An attempt the provider accepted can still fail, so neither count starts
    # again before the card is with its recipient.
    count = (
        "delivery_failures"
        if refusal is Refusal.FAILED
        else "delivery_refusals"
    )
    times = getattr(card, count) + 1
    setattr(card, count, times)
    card.save(
        update_fields=[
            "delivered_at",
            "delivery_refused_at",
            count,
        ]
    )
    logger.warning(
        "Gift card %s was not delivered: %s (%s of %s)",
        card.pk,
        refusal,
        times,
        MAX_DELIVERY_REFUSALS,
    )
    if times == MAX_DELIVERY_REFUSALS or not is_swept(card):
        tenant_celery.dispatch_on_commit(
            tasks.send_gift_card_not_delivered_email, [card.pk, refusal.value]
        )


def is_swept(card: GiftCard) -> bool:
    """Whether the daily sweep sends *card* at all: one staff issued without
    a delivery date is theirs to send."""
    return card.source == GiftCardSource.PURCHASE or card.deliver_at is not None
