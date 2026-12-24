"""What erasure takes off gift cards, and what it must leave so that a card
still reaches the person it was bought for."""

from __future__ import annotations

from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.utils import timezone

from giftcard.enum import GiftCardPurchaseStatus
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.services import GiftCardService
from giftcard.tasks import deliver_gift_card_email
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user

pytestmark = pytest.mark.django_db

ADDRESS = "buyer@example.test"
FRIEND = "friend@example.test"


@pytest.fixture
def account():
    user = UserAccountFactory(email=ADDRESS, num_addresses=0)
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email=ADDRESS, verified=True, primary=True
    )
    return user


def _purchase(**fields):
    return GiftCardPurchaseFactory(
        **{
            "buyer_email": ADDRESS,
            "sender_name": "Maria",
            "recipient_email": FRIEND,
            "recipient_name": "Nikos",
            "message": "Happy birthday",
        }
        | fields
    )


def _details(row):
    row.refresh_from_db()
    return (
        row.buyer_email.endswith("@deleted.invalid"),
        row.sender_name == "Maria",
        row.recipient_email == FRIEND,
        row.recipient_name == "Nikos",
        row.message,
    )


@pytest.mark.parametrize("guest", [False, True], ids=["own", "guest"])
def test_a_paid_purchase_loses_the_buyer_and_whom_it_was_for(account, guest):
    purchase = _purchase(
        buyer=None if guest else account,
        buyer_email=ADDRESS.upper() if guest else ADDRESS,
    )
    card = GiftCardService.complete_purchase(purchase)

    anonymise_and_delete_user(account)

    assert _details(purchase) == (True, False, False, False, "")
    # The card is the recipient's: it keeps what it was minted with.
    card.refresh_from_db()
    assert (card.recipient_email, card.message) == (FRIEND, "Happy birthday")
    assert card.balance == purchase.amount


def test_an_unpaid_purchase_keeps_what_its_card_is_minted_from(account):
    purchase = _purchase(buyer=None)

    anonymise_and_delete_user(account)

    assert purchase.status == GiftCardPurchaseStatus.PENDING
    assert _details(purchase) == (True, False, True, True, "Happy birthday")


def test_a_purchase_that_is_not_the_subjects_is_untouched(account):
    stranger = _purchase(buyer=None, buyer_email="stranger@example.test")
    theirs = _purchase(buyer=UserAccountFactory(num_addresses=0))

    anonymise_and_delete_user(account)

    for purchase in (stranger, theirs):
        purchase.refresh_from_db()
        assert (purchase.sender_name, purchase.recipient_email) == (
            "Maria",
            FRIEND,
        )


def test_a_scheduled_card_for_somebody_else_is_still_sent(account):
    switch_store_settings(GIFT_CARDS_ENABLED=True)
    card = GiftCardService.complete_purchase(
        _purchase(buyer=account, deliver_at=timezone.now() + timedelta(days=30))
    )

    anonymise_and_delete_user(account)
    mail.outbox.clear()
    result = deliver_gift_card_email.run(card.pk)

    assert result["status"] == "success"
    assert [message.to for message in mail.outbox] == [[FRIEND]]


def test_a_card_the_subject_bought_for_their_own_address_loses_it(account):
    card = GiftCardService.complete_purchase(
        _purchase(buyer=account, recipient_email=ADDRESS.upper())
    )

    anonymise_and_delete_user(account)

    card.refresh_from_db()
    assert card.recipient_email == ""
    assert card.recipient_name != "Nikos"
