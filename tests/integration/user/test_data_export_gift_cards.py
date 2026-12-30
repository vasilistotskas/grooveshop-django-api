"""The data export lists the gift cards the subject bought and those linked to
their account."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from allauth.account.models import EmailAddress
from djmoney.money import Money

from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.services import GiftCardService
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


def test_lists_the_cards_linked_to_the_account_without_their_codes():
    account = _account("holder@example.test")
    issued = GiftCardFactory(
        issued_to=account,
        initial_value=Money("30.00", "EUR"),
        recipient_email="holder@example.test",
        recipient_name="Eleni",
        sender_name="The store",
        message="Sorry for the delay",
        expires_at=datetime(2031, 1, 31, 12, 0, tzinfo=UTC),
    )
    purchase = GiftCardPurchaseFactory(buyer=account)
    bought = GiftCardService.complete_purchase(purchase, payment_id="pi_1")
    assert bought is not None
    GiftCardFactory(
        issued_to=_account("someone@example.test"),
        recipient_email="holder@example.test",
    )
    GiftCardFactory(recipient_email="stranger@example.test")

    data = compile_user_data(account)
    issued.refresh_from_db()

    assert [(row["id"], row["purchase_id"]) for row in data["gift_cards"]] == [
        (issued.pk, None),
        (bought.pk, purchase.pk),
    ]
    assert data["gift_cards"][0] == {
        "id": issued.pk,
        "purchase_id": None,
        "status": "ACTIVE",
        "value": {"amount": "30.00", "currency": "EUR"},
        "sender_name": "The store",
        "recipient_email": "holder@example.test",
        "recipient_name": "Eleni",
        "message": "Sorry for the delay",
        "expires_at": "2031-01-31T14:00:00+02:00",
        "created_at": issued.created_at.isoformat(),
    }
    assert issued.code not in str(data)
    assert bought.code not in str(data)
