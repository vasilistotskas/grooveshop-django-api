"""What erasure takes off gift cards, and what it must leave so that a card
still reaches the person it was bought for."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import mail
from django.db import transaction
from django.utils import timezone

from giftcard import disputes
from giftcard.enum import GiftCardPurchaseStatus
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import GiftCard, GiftCardPurchase
from giftcard.services import GiftCardService
from giftcard.tasks import (
    deliver_gift_card_email,
    send_gift_card_purchase_receipt,
)
from tests.utils.concurrency import in_thread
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
    assert card is not None

    anonymise_and_delete_user(account)

    assert _details(purchase) == (True, False, False, False, "")
    # The card is the recipient's: it keeps what it was minted with.
    card.refresh_from_db()
    assert (card.recipient_email, card.message) == (FRIEND, "Happy birthday")
    assert card.balance == purchase.amount


@pytest.mark.parametrize(
    "state",
    [GiftCardPurchaseStatus.PENDING, GiftCardPurchaseStatus.FAILED],
)
def test_an_unpaid_purchase_keeps_what_its_card_is_minted_from(account, state):
    purchase = _purchase(buyer=None, status=state)

    anonymise_and_delete_user(account)

    purchase.refresh_from_db()
    assert (purchase.buyer_email, purchase.sender_name) == ("", "")
    assert (
        purchase.recipient_email,
        purchase.recipient_name,
        purchase.message,
    ) == (FRIEND, "Nikos", "Happy birthday")


def test_an_unpaid_purchase_for_oneself_loses_the_recipient_too(account):
    purchase = _purchase(buyer=None, recipient_email=ADDRESS)

    anonymise_and_delete_user(account)

    purchase.refresh_from_db()
    assert (purchase.recipient_email, purchase.message) == ("", "")
    assert purchase.recipient_name != "Nikos"


def test_a_canceled_purchase_loses_whom_it_was_for(account):
    purchase = _purchase(buyer=account)
    GiftCardService.complete_purchase(purchase)
    disputes.lose_dispute(purchase, "dp_1")
    purchase.refresh_from_db()
    assert purchase.status == GiftCardPurchaseStatus.CANCELED

    anonymise_and_delete_user(account)

    purchase.refresh_from_db()
    assert _details(purchase) == (True, False, False, False, "")


def test_what_staff_wrote_of_a_dispute_is_cleared(account):
    purchase = _purchase(buyer=account)
    GiftCardService.complete_purchase(purchase)
    disputes.open_dispute(purchase, "dp_1")
    purchase.disputes.update(close_reason="Maria called", closed_by_id=7)

    anonymise_and_delete_user(account)

    dispute = purchase.disputes.get()
    assert (dispute.dispute_id, dispute.close_reason, dispute.closed_by_id) == (
        "dp_1",
        "",
        7,
    )


def test_a_payment_after_the_erasure_names_nobody_who_left(account):
    switch_store_settings(GIFT_CARDS_ENABLED=True)
    purchase = _purchase(buyer=account)
    anonymise_and_delete_user(account)
    purchase.refresh_from_db()

    card = GiftCardService.complete_purchase(purchase)
    assert card is not None

    assert send_gift_card_purchase_receipt.run(purchase.pk) == {
        "status": "skipped",
        "reason": "no_buyer_email",
    }
    assert (card.recipient_email, card.sender_name) == (FRIEND, "")


@pytest.mark.parametrize(
    ("guest", "address"),
    [(True, ADDRESS), (False, "old@example.test")],
    ids=["guest", "an address the account no longer has"],
)
def test_a_card_bought_for_oneself_loses_the_buyer(account, guest, address):
    card = GiftCardService.complete_purchase(
        _purchase(
            buyer=None if guest else account,
            buyer_email=ADDRESS if guest else address,
            recipient_email=address,
        )
    )
    assert card is not None

    anonymise_and_delete_user(account)

    card.refresh_from_db()
    assert (card.recipient_email, card.sender_name, card.message) == (
        "",
        "",
        "",
    )
    assert card.recipient_name != "Nikos"


@pytest.mark.django_db(transaction=True)
def test_a_payment_landing_during_the_erasure_is_waited_for(account):
    purchase = _purchase(buyer=account, recipient_email=ADDRESS)
    holding, release = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def pay():
        with transaction.atomic():
            row = GiftCardPurchase.objects.select_for_update().get(
                pk=purchase.pk
            )
            holding.set()
            assert release.wait(30)
            GiftCardService.complete_purchase(row)

    webhook = in_thread(pay, failures)
    assert holding.wait(30), failures
    erasure = in_thread(
        lambda: anonymise_and_delete_user(
            get_user_model().objects.get(pk=account.pk)
        ),
        failures,
    )
    assert erasure.blocked_within(30), failures
    release.set()
    webhook.finish(60)
    erasure.finish(60)

    assert not failures, failures
    purchase.refresh_from_db()
    assert _details(purchase) == (True, False, False, False, "")
    card = GiftCard.objects.get(purchase=purchase)
    assert (card.recipient_email, card.message) == ("", "")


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
    assert card is not None

    anonymise_and_delete_user(account)
    mail.outbox.clear()
    result = deliver_gift_card_email.run(card.pk)

    assert result["status"] == "success"
    assert [message.to for message in mail.outbox] == [[FRIEND]]


def test_a_card_typed_with_capitals_for_oneself_loses_it(account):
    card = GiftCardService.complete_purchase(
        _purchase(buyer=account, recipient_email=ADDRESS.upper())
    )
    assert card is not None

    anonymise_and_delete_user(account)

    card.refresh_from_db()
    assert card.recipient_email == ""
