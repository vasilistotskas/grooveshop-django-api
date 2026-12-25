"""Who paid for a gift card gets it delivered: whatever kept the card from
its recipient, the daily sweep sends it, once
(``GiftCardQuerySet.due_for_delivery``)."""

from __future__ import annotations

import smtplib
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from giftcard.enum import (
    GiftCardSource,
    GiftCardStatus,
    GiftCardTransactionKind,
)
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.services import GiftCardService
from giftcard.tasks import deliver_gift_card_email, deliver_scheduled_gift_cards
from tests.utils.emails import fails_for
from tests.utils.store_settings import switch_store_settings

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("money_store"),
]

FRIEND = "friend@example.com"


def _pay(**purchase) -> GiftCard:
    """A purchase for ``FRIEND`` whose payment lands now."""
    card = GiftCardService.complete_purchase(
        GiftCardPurchaseFactory(recipient_email=FRIEND, **purchase)
    )
    assert card is not None
    return card


def _pay_and_lose_the_task(**purchase) -> GiftCard:
    """The purchase's own delivery never runs: its message is gone."""
    with patch("giftcard.services.dispatch_on_commit"):
        return _pay(**purchase)


def _sent_to_friend() -> int:
    return [message.to for message in mail.outbox].count([FRIEND])


def _sweep() -> int:
    """Run the daily sweep and return how many cards ``FRIEND`` was sent."""
    mail.outbox.clear()
    deliver_scheduled_gift_cards.run()
    return _sent_to_friend()


@pytest.mark.parametrize(
    "deliver_in",
    [None, timedelta(hours=-1)],
    ids=["at once", "a date already past"],
)
def test_paid_while_gift_cards_are_off_it_is_sent_once_they_are_on(deliver_in):
    switch_store_settings(GIFT_CARDS_ENABLED=False)
    card = _pay(deliver_at=deliver_in and timezone.now() + deliver_in)
    assert _sent_to_friend() == 0
    assert _sweep() == 0

    switch_store_settings(GIFT_CARDS_ENABLED=True)

    assert _sweep() == 1
    card.refresh_from_db()
    assert card.delivered_at is not None
    assert _sweep() == 0


def test_a_mail_that_failed_for_good_is_tried_again():
    card = _pay_and_lose_the_task()
    refused = smtplib.SMTPDataError(554, b"rejected")
    with (
        fails_for(FRIEND, refused, times=1),
        pytest.raises(smtplib.SMTPDataError),
    ):
        deliver_gift_card_email.run(card.pk)

    assert _sweep() == 1
    assert _sweep() == 0


def test_a_delivery_whose_task_was_lost_is_sent():
    _pay_and_lose_the_task()

    assert _sweep() == 1
    assert _sweep() == 0


def test_a_paid_card_is_sent_at_once():
    _pay()

    assert _sent_to_friend() == 1
    assert _sweep() == 0


def test_a_card_for_a_later_date_waits_for_it():
    card = _pay(deliver_at=timezone.now() + timedelta(days=2))
    assert _sent_to_friend() == 0
    assert _sweep() == 0

    GiftCard.objects.filter(pk=card.pk).update(deliver_at=timezone.now())

    assert _sweep() == 1


def test_a_card_staff_issued_without_a_date_is_theirs_to_send():
    GiftCardFactory(recipient_email=FRIEND, source=GiftCardSource.ADMIN)

    assert _sweep() == 0


@pytest.mark.parametrize(
    "state",
    [
        {"status": GiftCardStatus.DISABLED},
        {"expires_at": timezone.now() - timedelta(days=1)},
        {"recipient_email": ""},
    ],
    ids=["blocked", "expired", "no recipient"],
)
def test_a_card_nobody_can_use_is_not_sent(state):
    card = _pay_and_lose_the_task()
    GiftCard.objects.filter(pk=card.pk).update(**state)

    assert deliver_scheduled_gift_cards.run() == {
        "status": "success",
        "sent": 0,
    }


def test_a_card_already_spent_is_not_sent():
    """The buyer gave its code themselves."""
    card = _pay_and_lose_the_task()
    GiftCardTransaction.objects.create(
        gift_card=card,
        kind=GiftCardTransactionKind.REDEEM,
        amount=Decimal(-50),
    )

    assert _sweep() == 0


def test_a_card_spent_in_part_is_sent():
    card = _pay_and_lose_the_task()
    GiftCardTransaction.objects.create(
        gift_card=card,
        kind=GiftCardTransactionKind.REDEEM,
        amount=Decimal(-20),
    )

    assert _sweep() == 1
