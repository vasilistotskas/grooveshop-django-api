"""A gift card's code is the money on it, so no log record carries it: a
card is named by its id."""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from giftcard import disputes
from giftcard.enum import GiftCardTransactionKind
from giftcard.factories import GiftCardFactory, GiftCardPurchaseFactory
from giftcard.models import GiftCard, GiftCardTransaction
from giftcard.services import GiftCardService
from giftcard.tasks import deliver_gift_card_email
from order.factories.order import OrderFactory

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("money_store"),
]


def _assert_named_by_id(caplog, card: GiftCard, message: str) -> None:
    """A record starting with *message* was logged, and none holds the code:
    not in its text, its arguments or its extra fields."""
    assert any(
        record.getMessage().startswith(message) for record in caplog.records
    )
    leaking = [
        record.getMessage()
        for record in caplog.records
        if card.code in f"{record.getMessage()} {vars(record)}"
    ]
    assert leaking == []


def test_a_delivery(caplog):
    card = GiftCardFactory(recipient_email="friend@example.com")

    with caplog.at_level(logging.DEBUG):
        deliver_gift_card_email.run(card.pk)

    _assert_named_by_id(caplog, card, f"Delivered gift card {card.pk}")


def test_a_payment_reversed(caplog):
    purchase = GiftCardPurchaseFactory()
    card = GiftCardService.complete_purchase(purchase)
    assert card is not None

    with caplog.at_level(logging.DEBUG):
        disputes.lose_dispute(purchase, "dp_1")

    _assert_named_by_id(
        caplog,
        card,
        f"Gift card {card.pk} voided after payment reversal of purchase "
        f"{purchase.uuid}",
    )


def test_a_refund_onto_an_expired_card(caplog):
    card = GiftCardFactory(expires_at=timezone.now() - timedelta(days=1))
    order = OrderFactory(num_order_items=0)
    GiftCardTransaction.objects.create(
        gift_card=card,
        kind=GiftCardTransactionKind.REDEEM,
        amount=Decimal(-20),
        order=order,
    )

    with caplog.at_level(logging.DEBUG):
        assert GiftCardService.credit_refund(order) == Decimal(20)

    _assert_named_by_id(caplog, card, f"Gift card {card.pk} had expired at ")
