"""Who paid for a gift card gets it delivered: whatever kept the card from
its recipient, the daily sweep sends it, once
(``GiftCardQuerySet.due_for_delivery``)."""

from __future__ import annotations

import smtplib
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from giftcard.enum import (
    GiftCardSource,
    GiftCardStatus,
    GiftCardTransactionKind,
)
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.services import GiftCardService
from giftcard.tasks import (
    deliver_gift_card_email,
    deliver_scheduled_gift_cards,
    send_gift_card_expiry_reminders,
)
from tests.utils.emails import fails_for
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.assert_english,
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


def _spend(card: GiftCard, amount: int) -> None:
    GiftCardTransaction.objects.create(
        gift_card=card,
        kind=GiftCardTransactionKind.REDEEM,
        amount=Decimal(-amount),
    )


def _resend(card: GiftCard) -> list[str]:
    """Staff press the card page's resend; returns what they are told."""
    client = Client()
    client.force_login(
        UserAccountFactory(admin=True),
        backend="tenant.auth_backends.PlatformStaffBackend",
    )
    mail.outbox.clear()
    response = client.post(
        reverse("admin:giftcard_giftcard_resend_delivery", args=[card.pk]),
        {"_form_submitted": "true"},
    )
    return [str(message) for message in get_messages(response.wsgi_request)]


def _remind(card: GiftCard) -> int:
    """Run the reminder sweep with *card* about to expire; returns how many
    emails ``FRIEND`` was sent."""
    GiftCard.objects.filter(pk=card.pk).update(
        expires_at=timezone.now() + timedelta(days=5)
    )
    mail.outbox.clear()
    send_gift_card_expiry_reminders.run()
    return _sent_to_friend()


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
    _spend(_pay_and_lose_the_task(), 50)

    assert _sweep() == 0


def test_a_card_spent_in_part_is_sent():
    _spend(_pay_and_lose_the_task(), 20)

    assert _sweep() == 1


def test_a_card_whose_payment_is_disputed_waits_for_the_dispute_to_be_won():
    card = _pay_and_lose_the_task()
    GiftCardService.open_dispute(card.purchase, "dp_1")
    assert _sweep() == 0

    GiftCardService.win_dispute(card.purchase, "dp_1")

    assert _sweep() == 1


def _expire(card: GiftCard) -> None:
    GiftCard.objects.filter(pk=card.pk).update(expires_at=timezone.now())


def _dispute(card: GiftCard) -> None:
    GiftCardService.open_dispute(card.purchase, "dp_1")


def _empty(card: GiftCard) -> None:
    _spend(card, 50)


@pytest.mark.parametrize("change", [_expire, _empty, _dispute])
def test_a_queued_card_that_changed_meanwhile_is_not_sent(change):
    card = _pay_and_lose_the_task()
    change(card)
    mail.outbox.clear()

    result = deliver_gift_card_email.run(card.pk)

    assert result == {"status": "skipped", "reason": "not_mailable"}
    assert _sent_to_friend() == 0
    card.refresh_from_db()
    assert card.delivered_at is None


def test_no_reminder_carries_the_code_while_the_payment_is_disputed():
    card = _pay()
    GiftCard.objects.filter(pk=card.pk).update(
        expires_at=timezone.now() + timedelta(days=5)
    )
    GiftCardService.open_dispute(card.purchase, "dp_1")
    mail.outbox.clear()
    assert send_gift_card_expiry_reminders.run()["sent"] == 0
    assert _sent_to_friend() == 0

    GiftCardService.win_dispute(card.purchase, "dp_1")

    assert send_gift_card_expiry_reminders.run()["sent"] == 1
    assert _sent_to_friend() == 1


def test_staff_send_a_card_again_before_its_date():
    card = _pay(deliver_at=timezone.now() + timedelta(days=2))

    assert _resend(card) == ["Delivery email queued."]
    assert _sent_to_friend() == 1


def test_staff_are_told_a_disputed_card_was_not_sent():
    card = _pay()
    card.refresh_from_db()
    GiftCardService.open_dispute(card.purchase, "dp_1")

    told = _resend(card)

    refusal = (
        "The card was not sent: it is blocked, expired or empty, it has no "
        "recipient email, or its payment is in dispute."
    )
    assert told == [refusal]
    assert _sent_to_friend() == 0
    sent_at = card.delivered_at
    card.refresh_from_db()
    assert card.delivered_at == sent_at


def test_a_card_waiting_for_its_date_is_not_reminded_of():
    card = _pay(deliver_at=timezone.now() + timedelta(days=2))
    assert _remind(card) == 0

    GiftCard.objects.filter(pk=card.pk).update(deliver_at=timezone.now())
    assert _sweep() == 1

    assert _remind(card) == 1


def test_a_card_due_and_unsent_is_reminded_of_once_it_is_sent():
    card = _pay_and_lose_the_task()
    assert _remind(card) == 0

    assert _sweep() == 1

    assert _remind(card) == 1


def test_a_staff_card_is_reminded_of_once_staff_sent_it():
    card = GiftCardFactory(recipient_email=FRIEND, source=GiftCardSource.ADMIN)
    assert _remind(card) == 0

    _resend(card)

    assert _remind(card) == 1
