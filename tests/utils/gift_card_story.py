"""One gift card purchase of 50 and what happens to its money: through the
public API, the Stripe webhooks and staff's moves (``docs/order/withdrawal.md``
§7.6)."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from djmoney.money import Money
from djstripe.models import Event
from rest_framework.test import APIClient

from giftcard.enum import (
    GiftCardTransactionKind,
)
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import (
    GiftCard,
    GiftCardTransaction,
    GiftCardWithdrawal,
)
from giftcard.services import GiftCardService
from giftcard.withdrawals import (
    GiftCardWithdrawalService,
    GiftCardWithdrawalStatusError,
)
from order.factories.order import OrderFactory
from order.webhooks.stripe.disputes import (
    handle_stripe_dispute_closed,
    handle_stripe_dispute_created,
)
from order.webhooks.stripe.refunds import (
    handle_stripe_charge_refunded,
    handle_stripe_refund_failed,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user

BUYER = "buyer@example.com"
STORE = "store@example.com"
INTENT = "pi_gc_money"


class Story:
    """One purchase of 50 and what happens to it."""

    def __init__(self, stripe: FakeStripeRefunds, *, buyer=None):
        self.stripe = stripe
        self.buyer = buyer
        self.purchase = GiftCardPurchaseFactory(
            amount=Money(Decimal(50), "EUR"),
            buyer=buyer,
            buyer_email=BUYER,
            provider_code="stripe",
            payment_id=INTENT,
            language_code="en",
        )
        card = GiftCardService.complete_purchase(
            self.purchase, payment_id=INTENT
        )
        assert card is not None
        self.card: GiftCard = card
        self.order = None
        self.refused = False
        mail.outbox.clear()

    def statement(self):
        return GiftCardWithdrawal.objects.filter(purchase=self.purchase).first()

    def event(self, event_type, data):
        event = Mock(spec=Event)
        event.id = f"evt_{uuid4().hex}"
        event.type = event_type
        event.data = {"object": data}
        return event

    def spend(self, amount):
        sent = len(mail.outbox)
        self.order = OrderFactory(num_order_items=0)
        # The order's own mail, if its random status sends one, says nothing
        # of the purchase.
        del mail.outbox[sent:]
        GiftCardTransaction.objects.create(
            gift_card=self.card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(amount),
            order=self.order,
        )

    def order_returned(self):
        GiftCardService.credit_refund(self.order)

    def withdraw(self):
        # Stripe dates a refund to the second: those made before are older.
        for refund in self.stripe.created:
            refund.created -= 60
        body = {
            "purchaseId": self.purchase.pk,
            "key": str(uuid4()),
            "fullName": "Maria Buyer",
        }
        client = APIClient()
        if self.buyer is None:
            body["email"] = BUYER
        else:
            client.force_authenticate(user=self.buyer)
        response = client.post(
            reverse("giftcard:giftcard-withdrawal"), body, format="json"
        )
        assert response.status_code == 201

    def provider_refunds(self, amount):
        self.stripe.refunded(INTENT, int(amount) * 100)
        total = sum(
            r.amount for r in self.stripe.created if r.status == "succeeded"
        )
        handle_stripe_charge_refunded(
            sender=None,
            event=self.event(
                "charge.refunded",
                {"id": "ch_1", "payment_intent": INTENT},
            ),
        )
        assert total == int(self.purchase_row().refunded_amount * 100)

    def refund_fails(self, index=-1):
        refund = self.stripe.created[index]
        refund.status = "failed"
        for event_type in ("refund.failed", "charge.refund.updated"):
            handle_stripe_refund_failed(
                sender=None,
                event=self.event(
                    event_type,
                    {
                        "id": refund.id,
                        "payment_intent": INTENT,
                        "amount": refund.amount,
                        "currency": "eur",
                    },
                ),
            )

    def staff_paid(self):
        GiftCardWithdrawalService.mark_refunded(self.statement())

    def staff_adjusts(self, amount):
        GiftCardTransaction.objects.create(
            gift_card=self.card,
            kind=GiftCardTransactionKind.ADJUST,
            amount=Decimal(amount),
            created_by_id=UserAccountFactory(admin=True).pk,
        )

    def admin_adjust_is_refused(self):
        assert self.card is not None
        client = Client()
        client.force_login(
            UserAccountFactory(admin=True),
            backend="tenant.auth_backends.PlatformStaffBackend",
        )
        response = client.post(
            reverse(
                "admin:giftcard_giftcard_adjust_balance", args=[self.card.pk]
            ),
            {"_form_submitted": "true", "amount": "-10", "reason": "x"},
        )
        assert response.status_code == 200

    def reject(self):
        try:
            GiftCardWithdrawalService.reject(self.statement(), "")
        except GiftCardWithdrawalStatusError:
            self.refused = True

    def erase_buyer(self):
        anonymise_and_delete_user(self.buyer)

    def _dispute(self, receiver, event_type, status):
        receiver(
            sender=None,
            event=self.event(
                event_type,
                {
                    "id": "dp_1",
                    "charge": "ch_1",
                    "payment_intent": INTENT,
                    "status": status,
                    "amount": 5000,
                    "currency": "eur",
                },
            ),
        )

    def dispute_opened(self):
        self._dispute(
            handle_stripe_dispute_created,
            "charge.dispute.created",
            "needs_response",
        )

    def dispute_lost(self):
        self._dispute(
            handle_stripe_dispute_closed, "charge.dispute.closed", "lost"
        )

    def dispute_won(self):
        self._dispute(
            handle_stripe_dispute_closed, "charge.dispute.closed", "won"
        )

    def expires(self):
        assert self.card is not None
        GiftCard.objects.filter(pk=self.card.pk).update(
            expires_at=timezone.now() - timedelta(days=1)
        )
        GiftCardService.expire_cards()

    def purchase_row(self):
        self.purchase.refresh_from_db()
        return self.purchase

    def play(self, events):
        """Each event is a method of this class, with its argument if any."""
        for event in events:
            if isinstance(event, str):
                getattr(self, event)()
            else:
                getattr(self, event[0])(event[1])

    def outcome(self):
        assert self.card is not None
        purchase = self.purchase_row()
        self.card.refresh_from_db()
        statement = self.statement()
        lookup = APIClient().post(
            reverse("giftcard:giftcard-withdrawal-lookup"),
            {"purchaseId": purchase.pk, "email": BUYER},
            format="json",
        )
        return {
            "card": self.card.balance.amount,
            "back": purchase.refunded_amount + purchase.refunded_by_staff,
            "owed": GiftCardWithdrawalService.owed(purchase),
            "lost": purchase.unrecovered_amount,
            "statement": None if statement is None else statement.status,
            "lookup": (
                lookup.json()["refundAmount"]
                if lookup.status_code == 200
                else lookup.status_code
            ),
        }

    def emails(self):
        """What each mail states, in the order they were sent. A mail it does
        not know fails the test."""
        return [_stated(message) for message in mail.outbox]


#: A sentence of each payment alert, what it stands for, and where its amount
#: is.
ALERTS = (
    ("Pay it back another way or", "refund failed", r"refund of (.+?) of"),
    ("voided when the purchase", "failed, voided", r"refund of (.+?) of"),
    ("Do not pay the buyer now", "failed, on hold", r"refund of (.+?) of"),
    ("Do not pay this refund", "failed, dispute lost", r"refund of (.+?) of"),
    ("cannot be recovered", "loss", r"but (.+?) had already"),
    ("unless you have already paid them", "pay", r"refund of (.+?) failed"),
    ("Do not pay it now", "dispute, on hold", r"a refund of (.+?)\. Do not"),
    ("is being disputed", "dispute", None),
)


def _stated(message):
    body = message.body
    if message.to == [BUYER]:
        return ("buyer", _amount(r"which is (.+?), to", body))
    if "To refund:" in body:
        hold = ", on hold" if "do not refund it now" in body else ""
        return (f"store{hold}", _amount(r"To refund: (.+)", body))
    told, pattern = next(
        (told, pattern) for text, told, pattern in ALERTS if text in body
    )
    return (told, None if pattern is None else _amount(pattern, body))


def _amount(pattern: str, body: str) -> int:
    found = re.search(pattern, body)
    assert found, body
    digits = re.search(r"\d+", found.group(1))
    assert digits is not None, found.group(1)
    return int(digits.group())
