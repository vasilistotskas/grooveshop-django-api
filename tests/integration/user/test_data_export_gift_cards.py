"""The data export lists the gift cards the subject bought."""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from djmoney.money import Money

from giftcard.factories import GiftCardPurchaseFactory
from user.factories.account import UserAccountFactory
from user.services.gdpr import compile_user_data

pytestmark = pytest.mark.django_db


def _account(email: str, *, verified: bool = True):
    account = UserAccountFactory(email=email, num_addresses=0)
    EmailAddress.objects.filter(user=account).delete()
    EmailAddress.objects.create(
        user=account, email=email, verified=verified, primary=True
    )
    return account


def test_lists_the_accounts_own_and_its_guest_purchases():
    account = _account("buyer@example.test")
    own = GiftCardPurchaseFactory(
        buyer=account,
        buyer_email="other-address@example.test",
        amount=Money("40.00", "EUR"),
        sender_name="Maria",
        recipient_email="friend@example.test",
        recipient_name="Nikos",
        message="Happy birthday",
    )
    guest = GiftCardPurchaseFactory(buyer_email="BUYER@example.test")
    GiftCardPurchaseFactory(
        buyer=_account("someone@example.test"),
        buyer_email="buyer@example.test",
    )
    GiftCardPurchaseFactory(buyer_email="stranger@example.test")

    listed = compile_user_data(account)["gift_card_purchases"]
    own.refresh_from_db()

    assert [row["id"] for row in listed] == [own.pk, guest.pk]
    assert listed[0] == {
        "id": own.pk,
        "uuid": str(own.uuid),
        "status": "PENDING",
        "amount": {"amount": "40.00", "currency": "EUR"},
        "buyer_email": "other-address@example.test",
        "sender_name": "Maria",
        "recipient_email": "friend@example.test",
        "recipient_name": "Nikos",
        "message": "Happy birthday",
        "deliver_at": None,
        "created_at": own.created_at.isoformat(),
    }


def test_an_unproven_address_reaches_no_guest_purchase():
    account = _account("buyer@example.test", verified=False)
    GiftCardPurchaseFactory(buyer_email="buyer@example.test")

    assert compile_user_data(account)["gift_card_purchases"] == []
