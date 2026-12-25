"""Withdrawing from a gift card purchase: the cases of
``docs/order/withdrawal.md`` §7.6, through the public API, the provider's
refund notices and staff's two moves."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from djstripe.models import Event
from extra_settings.models import Setting
from rest_framework.test import APIClient

from giftcard import disputes, tasks
from giftcard.enum import (
    GiftCardPurchaseStatus,
    GiftCardStatus,
    GiftCardTransactionKind,
    GiftCardWithdrawalStatus,
)
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import (
    GiftCard,
    GiftCardTransaction,
    GiftCardWithdrawal,
)
from giftcard.services import GiftCardError, GiftCardService
from giftcard.withdrawals import (
    GiftCardWithdrawalService,
    GiftCardWithdrawalStatusError,
)
from order.enum.withdrawal import OrderWithdrawalRefundedBy
from order.factories.order import OrderFactory
from order.webhooks.stripe.refunds import handle_stripe_charge_refunded
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

BUYER = "buyer@example.com"
INTENT = "pi_gc_withdrawal"
LOOKUP = "giftcard:giftcard-withdrawal-lookup"
CREATE = "giftcard:giftcard-withdrawal"


def _switch(on: bool) -> None:
    Setting.objects.update_or_create(
        name="GIFT_CARDS_ENABLED",
        defaults={"value_type": Setting.TYPE_BOOL, "value_bool": on},
    )


@pytest.fixture(autouse=True)
def _gift_cards():
    _switch(True)


def _purchase(*, buyer=None, email=BUYER, **kwargs):
    purchase = GiftCardPurchaseFactory(
        amount=Money(Decimal(50), "EUR"),
        buyer=buyer,
        buyer_email=email,
        provider_code="stripe",
        payment_id=INTENT,
        **kwargs,
    )
    card = GiftCardService.complete_purchase(purchase, payment_id=INTENT)
    mail.outbox.clear()
    return purchase, card


def _spend(card, amount, *, order=None):
    return GiftCardTransaction.objects.create(
        gift_card=card,
        kind=GiftCardTransactionKind.REDEEM,
        amount=-Decimal(amount),
        order=order,
    )


def _post(name, body, *, user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client.post(reverse(name), body, format="json")


def _lookup(purchase, email=BUYER, **kwargs):
    body = {"purchaseId": purchase.pk}
    if email is not None:
        body["email"] = email
    return _post(LOOKUP, body, **kwargs)


def _withdraw(purchase, email=BUYER, key=None, **kwargs):
    body = {
        "purchaseId": purchase.pk,
        "key": str(key or uuid4()),
        "fullName": "Maria Buyer",
    }
    if email is not None:
        body["email"] = email
    return _post(CREATE, body, **kwargs)


def _state(card):
    card.refresh_from_db()
    return card.status, card.balance.amount


def _refunded(cents):
    """Stripe's ``charge.refunded``, *cents* of the charge refunded so far."""
    event = Mock(spec=Event)
    event.id = f"evt_{cents}"
    event.type = "charge.refunded"
    event.data = {
        "object": {
            "id": "ch_1",
            "payment_intent": INTENT,
            "currency": "eur",
            "amount": 5000,
            "amount_refunded": cents,
        }
    }
    with FakeStripeRefunds() as stripe:
        stripe.refunded(INTENT, cents)
        handle_stripe_charge_refunded(sender=None, event=event)


@pytest.mark.parametrize(
    ("spent", "expired", "refunded_before", "owed"),
    [
        ("0", False, "0", 50),
        ("30", False, "0", 20),
        ("0", True, "0", 50),
        ("0", False, "10", 40),
    ],
    ids=["unspent", "partly spent", "expired unused", "refunded in part"],
)
def test_what_is_owed_is_the_unused_value_not_yet_refunded(
    spent, expired, refunded_before, owed
):
    purchase, card = _purchase()
    if spent != "0":
        _spend(card, spent)
    if expired:
        GiftCard.objects.filter(pk=card.pk).update(
            expires_at=timezone.now() - timedelta(days=1)
        )
        assert GiftCardService.expire_cards() == 1
    purchase.refunded_amount = Decimal(refunded_before)
    purchase.save(update_fields=["refunded_amount"])

    response = _lookup(purchase)

    assert response.status_code == 200
    body = response.json()
    assert (body["amount"], body["refundAmount"], body["currency"]) == (
        50,
        owed,
        "EUR",
    )


def test_a_statement_blocks_the_card_and_is_acknowledged(
    django_capture_on_commit_callbacks,
):
    purchase, card = _purchase()
    _spend(card, "30")

    with django_capture_on_commit_callbacks(execute=True):
        response = _withdraw(purchase)

    statement = GiftCardWithdrawal.objects.get()
    assert response.status_code == 201
    body = response.json()
    assert {
        name: body[name]
        for name in (
            "id",
            "purchaseId",
            "fullName",
            "email",
            "status",
            "refundAmount",
            "currency",
        )
    } == {
        "id": statement.pk,
        "purchaseId": purchase.pk,
        "fullName": "Maria Buyer",
        "email": BUYER,
        "status": "SUBMITTED",
        "refundAmount": 20,
        "currency": "EUR",
    }
    assert _state(card) == (GiftCardStatus.DISABLED, Decimal(20))
    [acknowledgement] = [m for m in mail.outbox if m.to == [BUYER]]
    assert str(purchase.pk) in acknowledgement.body
    assert "20" in acknowledgement.body
    with pytest.raises(GiftCardError) as refused:
        GiftCardService.plan_redemption(
            [card.code], Money(Decimal(10), "EUR"), without=(), lock=False
        )
    assert refused.value.reason == "gift_card_not_redeemable"


@pytest.mark.parametrize(
    "case",
    [
        "spent entirely",
        "payment reversed",
        "nothing left after refunds",
        "another email",
        "unknown number",
        "not paid",
        "period over",
        "account purchase by email",
    ],
)
def test_what_cannot_be_withdrawn_from_answers_one_404(case):
    email = BUYER
    purchase, card = _purchase(
        buyer=UserAccountFactory(email=BUYER)
        if case == "account purchase by email"
        else None
    )
    number = purchase.pk
    if case == "spent entirely":
        _spend(card, "50")
    elif case == "payment reversed":
        disputes.lose_dispute(purchase, "dp_1")
    elif case == "nothing left after refunds":
        _spend(card, "30")
        purchase.refunded_amount = Decimal(20)
        purchase.save(update_fields=["refunded_amount"])
    elif case == "another email":
        email = "someone@example.com"
    elif case == "unknown number":
        number = purchase.pk + 1000
    elif case == "not paid":
        purchase.status = GiftCardPurchaseStatus.PENDING
        purchase.save(update_fields=["status"])
    elif case == "period over":
        GiftCard.objects.filter(pk=card.pk).update(
            created_at=timezone.now() - timedelta(days=40)
        )

    lookup = _post(LOOKUP, {"purchaseId": number, "email": email})
    create = _post(
        CREATE,
        {
            "purchaseId": number,
            "email": email,
            "key": str(uuid4()),
            "fullName": "X",
        },
    )

    assert [(r.status_code, r.json()["code"]) for r in (lookup, create)] == [
        (404, "withdrawal_not_available"),
        (404, "withdrawal_not_available"),
    ]
    assert not GiftCardWithdrawal.objects.exists()


def test_the_period_is_the_one_the_store_had_when_it_was_bought():
    Setting.objects.update_or_create(
        name="RETURN_WINDOW_DAYS",
        defaults={"value_type": Setting.TYPE_INT, "value_int": 60},
    )
    purchase, card = _purchase()
    Setting.objects.filter(name="RETURN_WINDOW_DAYS").update(value_int=14)
    GiftCard.objects.filter(pk=card.pk).update(
        created_at=timezone.now() - timedelta(days=40)
    )

    assert purchase.withdrawal_period_days == 60
    assert _lookup(purchase).status_code == 200


def test_only_the_signed_in_buyer_opens_an_account_purchase():
    buyer = UserAccountFactory(email=BUYER)
    purchase, _card = _purchase(buyer=buyer)

    answers = [
        _lookup(purchase, email=None, user=user).status_code
        for user in (buyer, UserAccountFactory())
    ]

    assert answers == [200, 404]
    assert _lookup(purchase, email=None).status_code == 400


def test_two_statements_record_one(django_capture_on_commit_callbacks):
    purchase, _card = _purchase()
    key = uuid4()

    with django_capture_on_commit_callbacks(execute=True):
        first = _withdraw(purchase, key=key)
        again = _withdraw(purchase, key=key)
        other = _withdraw(purchase)

    assert (first.status_code, again.status_code, other.status_code) == (
        201,
        201,
        404,
    )
    assert first.json()["id"] == again.json()["id"]
    assert GiftCardWithdrawal.objects.count() == 1
    assert len([m for m in mail.outbox if m.to == [BUYER]]) == 1


def test_the_refund_of_the_rest_closes_the_statement_and_empties_the_card():
    purchase, card = _purchase()
    _spend(card, "30")
    _withdraw(purchase)

    _refunded(1000)
    short = GiftCardWithdrawal.objects.get()
    assert (short.status, _state(card)) == (
        GiftCardWithdrawalStatus.SUBMITTED,
        (GiftCardStatus.DISABLED, Decimal(20)),
    )

    _refunded(2000)
    closed = GiftCardWithdrawal.objects.get()
    assert (
        closed.status,
        closed.refunded_by,
        _state(card),
    ) == (
        GiftCardWithdrawalStatus.REFUNDED,
        OrderWithdrawalRefundedBy.REFUNDS,
        (GiftCardStatus.DISABLED, Decimal(0)),
    )


def test_a_full_refund_of_an_unspent_card_closes_the_statement():
    purchase, card = _purchase()
    _withdraw(purchase)

    _refunded(5000)

    purchase.refresh_from_db()
    statement = GiftCardWithdrawal.objects.get()
    assert (purchase.status, statement.status, _state(card)) == (
        GiftCardPurchaseStatus.CANCELED,
        GiftCardWithdrawalStatus.REFUNDED,
        (GiftCardStatus.DISABLED, Decimal(0)),
    )
    assert purchase.unrecovered_amount == 0


def test_value_returning_to_the_card_opens_a_closed_statement_again(
    django_capture_on_commit_callbacks,
):
    purchase, card = _purchase()
    order = OrderFactory(num_order_items=0)
    _spend(card, "30", order=order)
    _withdraw(purchase)
    _refunded(2000)

    with django_capture_on_commit_callbacks(execute=True):
        GiftCardService.credit_refund(order)

    statement = GiftCardWithdrawal.objects.get()
    purchase.refresh_from_db()
    assert (
        statement.status,
        statement.refunded_by,
        GiftCardWithdrawalService.owed(purchase),
        _state(card),
    ) == (
        GiftCardWithdrawalStatus.SUBMITTED,
        "",
        Decimal(30),
        (GiftCardStatus.DISABLED, Decimal(30)),
    )

    _refunded(5000)

    assert (
        GiftCardWithdrawal.objects.get().status,
        _state(card),
    ) == (
        GiftCardWithdrawalStatus.REFUNDED,
        (GiftCardStatus.DISABLED, Decimal(0)),
    )


def test_value_returning_before_the_refund_adds_to_what_is_owed():
    purchase, card = _purchase()
    order = OrderFactory(num_order_items=0)
    _spend(card, "30", order=order)
    _withdraw(purchase)

    GiftCardService.credit_refund(order)

    purchase.refresh_from_db()
    assert GiftCardWithdrawalService.owed(purchase) == Decimal(50)
    assert _state(card) == (GiftCardStatus.DISABLED, Decimal(50))


def test_staff_marking_it_refunded_empties_the_card():
    purchase, card = _purchase()
    _withdraw(purchase)
    statement = GiftCardWithdrawal.objects.get()

    GiftCardWithdrawalService.mark_refunded(statement)

    assert (statement.status, statement.refunded_by, _state(card)) == (
        GiftCardWithdrawalStatus.REFUNDED,
        OrderWithdrawalRefundedBy.STAFF,
        (GiftCardStatus.DISABLED, Decimal(0)),
    )


def test_rejecting_gives_the_card_back_with_the_time_it_was_blocked(
    django_capture_on_commit_callbacks,
):
    purchase, card = _purchase()
    expires = GiftCard.objects.get(pk=card.pk).expires_at
    _withdraw(purchase)
    GiftCardWithdrawal.objects.update(
        submitted_at=timezone.now() - timedelta(days=3)
    )
    statement = GiftCardWithdrawal.objects.get()

    with django_capture_on_commit_callbacks(execute=True):
        GiftCardWithdrawalService.reject(statement, "Agreed with the buyer")

    card.refresh_from_db()
    assert card.status == GiftCardStatus.ACTIVE
    assert card.expires_at - expires >= timedelta(days=3)
    assert card.expires_at - expires < timedelta(days=3, minutes=1)
    # A rejected statement leaves room for another.
    assert _lookup(purchase).status_code == 200


def test_rejecting_is_refused_once_money_went_back():
    purchase, card = _purchase()
    _spend(card, "30")
    _withdraw(purchase)
    _refunded(500)
    statement = GiftCardWithdrawal.objects.get()

    with pytest.raises(GiftCardWithdrawalStatusError):
        GiftCardWithdrawalService.reject(statement, "no")

    assert _state(card) == (GiftCardStatus.DISABLED, Decimal(20))


def test_a_blocked_card_is_not_sent_to_its_recipient(
    django_capture_on_commit_callbacks,
):
    purchase, card = _purchase()
    GiftCard.objects.filter(pk=card.pk).update(delivered_at=None)
    _withdraw(purchase)

    result = tasks.deliver_gift_card_email.run(card.pk)

    assert result == {"status": "skipped", "reason": "not_mailable"}


def test_it_stays_open_with_gift_cards_switched_off():
    purchase, _card = _purchase()
    _switch(False)

    assert _lookup(purchase).status_code == 200
