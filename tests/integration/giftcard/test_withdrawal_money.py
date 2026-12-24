"""What a withdrawn gift card purchase owes, event by event: the table of
``docs/order/withdrawal.md`` §7.6, one case per row, through the public API,
the Stripe webhooks and staff's moves."""

from __future__ import annotations

import re
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from djmoney.money import Money
from djstripe.models import Event
from extra_settings.models import Setting
from rest_framework.test import APIClient

from giftcard.enum import (
    GiftCardPurchaseStatus,
    GiftCardTransactionKind,
    GiftCardWithdrawalStatus,
)
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.models import GiftCardTransaction, GiftCardWithdrawal
from giftcard.services import GiftCardService
from giftcard.withdrawals import (
    GiftCardWithdrawalService,
    GiftCardWithdrawalStatusError,
)
from order.factories.order import OrderFactory
from order.webhooks.stripe.refunds import (
    handle_stripe_charge_refunded,
    handle_stripe_refund_failed,
    handle_stripe_refund_made,
)
from tests.utils.staff import (
    bind_store_tenant,
    store_tenant,
    unbind_store_tenant,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories.account import UserAccountFactory
from user.services.gdpr import anonymise_and_delete_user

pytestmark = pytest.mark.django_db

BUYER = "buyer@example.com"
STORE = "store@example.com"
INTENT = "pi_gc_money"


@pytest.fixture(autouse=True)
def _store(settings):
    settings.NUXT_BASE_URL = "https://shop.example"
    previous = bind_store_tenant(
        store_tenant(
            "money_store",
            contact_email=STORE,
            owner_email=STORE,
            gift_cards_enabled=True,
            default_locale="en",
            available_locales=["en"],
        )
    )
    Setting.objects.update_or_create(
        name="GIFT_CARDS_ENABLED",
        defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
    )
    yield
    unbind_store_tenant(previous)


class _Story:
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
        self.card = GiftCardService.complete_purchase(
            self.purchase, payment_id=INTENT
        )
        self.order = None
        self.refused = False
        mail.outbox.clear()

    def statement(self):
        return GiftCardWithdrawal.objects.filter(purchase=self.purchase).first()

    def _event(self, event_type, data):
        event = Mock(spec=Event)
        event.id = f"evt_{uuid4().hex}"
        event.type = event_type
        event.data = {"object": data}
        return event

    def spend(self, amount):
        self.order = OrderFactory(num_order_items=0)
        GiftCardTransaction.objects.create(
            gift_card=self.card,
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(amount),
            order=self.order,
        )

    def order_returned(self):
        GiftCardService.credit_refund(self.order)

    def withdraw(self):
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
            event=self._event(
                "charge.refunded",
                {"id": "ch_1", "payment_intent": INTENT},
            ),
        )
        assert total == int(self.purchase_row().refunded_amount * 100)

    def refund_fails(self):
        refund = self.stripe.created[-1]
        refund.status = "failed"
        for event_type in ("refund.failed", "charge.refund.updated"):
            handle_stripe_refund_failed(
                sender=None,
                event=self._event(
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

    def dispute_lost(self):
        GiftCardService.handle_purchase_reversal(self.purchase_row())

    def purchase_row(self):
        self.purchase.refresh_from_db()
        return self.purchase

    def outcome(self):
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
            "back": GiftCardWithdrawalService.paid_back(purchase),
            "owed": GiftCardWithdrawalService.owed(purchase),
            "statement": None if statement is None else statement.status,
            "lookup": (
                lookup.json()["refundAmount"]
                if lookup.status_code == 200
                else lookup.status_code
            ),
        }

    def emails(self):
        """The amounts each mail states, in the order they were sent."""
        sent = []
        for message in mail.outbox:
            if message.to == [BUYER]:
                found = re.search(r"which is (.+?), to", message.body)
                if found:
                    sent.append(("buyer", _amount(found.group(1))))
            elif "To refund:" in message.body:
                found = re.search(r"To refund: (.+)", message.body)
                sent.append(("store", _amount(found.group(1))))
            elif "failed" in message.subject:
                sent.append(("payment alert", None))
        return sent


def _amount(text: str) -> int:
    return int(re.search(r"\d+", text).group())


S, R, X = (
    GiftCardWithdrawalStatus.SUBMITTED,
    GiftCardWithdrawalStatus.REFUNDED,
    GiftCardWithdrawalStatus.REJECTED,
)
AT_50 = [("buyer", 50), ("store", 50)]
AT_20 = [("buyer", 20), ("store", 20)]
CLOSED = [("spend", 30), "withdraw", ("provider_refunds", 20)]
BY_HAND = [("spend", 30), "withdraw", "staff_paid"]

#: events, card, back, owed, statement, lookup, emails
TABLE = {
    "none": ([], 50, 0, 50, None, 50, []),
    "spend 30": ([("spend", 30)], 20, 0, 20, None, 20, []),
    "spend 50": ([("spend", 50)], 0, 0, 0, None, 404, []),
    "statement": (["withdraw"], 50, 0, 50, S, 404, AT_50),
    "spend 30, statement": (
        [("spend", 30), "withdraw"],
        20,
        0,
        20,
        S,
        404,
        AT_20,
    ),
    "spend 30, returned, statement": (
        [("spend", 30), "order_returned", "withdraw"],
        50,
        0,
        50,
        S,
        404,
        AT_50,
    ),
    "spend 30, statement, returned": (
        [("spend", 30), "withdraw", "order_returned"],
        50,
        0,
        50,
        S,
        404,
        AT_20,
    ),
    "provider refunds 10": (
        [("provider_refunds", 10)],
        50,
        10,
        40,
        None,
        40,
        [],
    ),
    "provider refunds 10, statement": (
        [("provider_refunds", 10), "withdraw"],
        50,
        10,
        40,
        S,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "statement, provider refunds 20": (
        ["withdraw", ("provider_refunds", 20)],
        50,
        20,
        30,
        S,
        404,
        AT_50,
    ),
    "closed by the provider": (CLOSED, 0, 20, 0, R, 404, AT_20),
    "closed, returned": (
        [*CLOSED, "order_returned"],
        30,
        20,
        30,
        S,
        404,
        [*AT_20, ("store", 30)],
    ),
    "closed, returned, provider refunds 30": (
        [*CLOSED, "order_returned", ("provider_refunds", 30)],
        0,
        50,
        0,
        R,
        404,
        [*AT_20, ("store", 30)],
    ),
    "staff paid by hand": (BY_HAND, 0, 20, 0, R, 404, AT_20),
    "by hand, returned": (
        [*BY_HAND, "order_returned"],
        30,
        20,
        30,
        S,
        404,
        [*AT_20, ("store", 30)],
    ),
    "by hand, returned, provider refunds 30": (
        [*BY_HAND, "order_returned", ("provider_refunds", 30)],
        0,
        50,
        0,
        R,
        404,
        [*AT_20, ("store", 30)],
    ),
    "provider refunds 30 for 20 owed, returned": (
        [
            ("spend", 30),
            "withdraw",
            ("provider_refunds", 30),
            "order_returned",
        ],
        30,
        30,
        20,
        S,
        404,
        [*AT_20, ("store", 20)],
    ),
    "staff remove 10": (
        [("staff_adjusts", -10)],
        40,
        0,
        40,
        None,
        40,
        [],
    ),
    "staff remove 10 and put it back": (
        [("staff_adjusts", -10), ("staff_adjusts", 10)],
        50,
        0,
        50,
        None,
        50,
        [],
    ),
    "provider refunds 10, staff remove 10": (
        [("provider_refunds", 10), ("staff_adjusts", -10)],
        40,
        10,
        40,
        None,
        40,
        [],
    ),
    "statement, staff adjust": (
        ["withdraw", "admin_adjust_is_refused"],
        50,
        0,
        50,
        S,
        404,
        AT_50,
    ),
    "closed, the refund fails": (
        [*CLOSED, "refund_fails"],
        0,
        0,
        20,
        S,
        404,
        [*AT_20, ("store", 20), ("payment alert", None)],
    ),
    "refunded in full, the refund fails": (
        ["withdraw", ("provider_refunds", 50), "refund_fails"],
        0,
        0,
        50,
        S,
        404,
        [*AT_50, ("store", 50), ("payment alert", None)],
    ),
    "partly refunded, the refund fails": (
        [("spend", 30), "withdraw", ("provider_refunds", 10), "refund_fails"],
        20,
        0,
        20,
        S,
        404,
        [*AT_20, ("payment alert", None)],
    ),
    "statement, reject": (
        ["withdraw", "reject"],
        50,
        0,
        50,
        X,
        50,
        AT_50,
    ),
    "money back, reject": (
        [("spend", 30), "withdraw", ("provider_refunds", 5), "reject"],
        20,
        5,
        15,
        S,
        404,
        AT_20,
    ),
    "statement, dispute lost": (
        ["withdraw", "dispute_lost"],
        0,
        0,
        0,
        R,
        404,
        AT_50,
    ),
    "removed, refunded in the rest": (
        [("staff_adjusts", -10), "withdraw", ("provider_refunds", 40)],
        0,
        40,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "removed, paid by hand": (
        [("staff_adjusts", -10), "withdraw", "staff_paid"],
        0,
        40,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "removed, spent, paid by hand, returned": (
        [
            ("staff_adjusts", -10),
            ("spend", 20),
            "withdraw",
            "staff_paid",
            "order_returned",
        ],
        20,
        20,
        20,
        S,
        404,
        [*AT_20, ("store", 20)],
    ),
    "removed, refunded, statement, adjust, refunded": (
        [
            ("staff_adjusts", -10),
            ("provider_refunds", 10),
            "withdraw",
            "admin_adjust_is_refused",
            ("provider_refunds", 40),
        ],
        0,
        50,
        0,
        R,
        404,
        [("buyer", 40), ("store", 40)],
    ),
    "refunded in full, the refund fails, reject": (
        ["withdraw", ("provider_refunds", 50), "refund_fails", "reject"],
        50,
        0,
        50,
        X,
        50,
        [*AT_50, ("store", 50), ("payment alert", None)],
    ),
    "closed, the refund fails, reject": (
        [*CLOSED, "refund_fails", "reject"],
        20,
        0,
        20,
        X,
        20,
        [*AT_20, ("store", 20), ("payment alert", None)],
    ),
}


def _play(story, events):
    for event in events:
        if isinstance(event, str):
            getattr(story, event)()
        else:
            getattr(story, event[0])(event[1])


@pytest.mark.parametrize("row", TABLE, ids=list(TABLE))
def test_what_is_owed_after_these_events(
    row, django_capture_on_commit_callbacks
):
    events, card, back, owed, statement, lookup, emails = TABLE[row]
    with FakeStripeRefunds() as stripe:
        story = _Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            _play(story, events)

        assert story.outcome() == {
            "card": Decimal(card),
            "back": Decimal(back),
            "owed": Decimal(owed),
            "statement": statement,
            "lookup": lookup,
        }
        assert story.emails() == emails
        assert story.refused == (row == "money back, reject")


def test_erasing_the_buyer_keeps_what_is_owed(
    django_capture_on_commit_callbacks,
):
    with FakeStripeRefunds() as stripe:
        story = _Story(stripe, buyer=UserAccountFactory(email=BUYER))
        with django_capture_on_commit_callbacks(execute=True):
            _play(story, [("spend", 30), "withdraw", "erase_buyer"])

        assert story.outcome() == {
            "card": Decimal(20),
            "back": Decimal(0),
            "owed": Decimal(20),
            "statement": S,
            "lookup": 404,
        }
        assert story.statement().full_name != "Maria Buyer"


def test_a_refund_that_needed_the_buyer_closes_the_statement_when_made(
    django_capture_on_commit_callbacks,
):
    """``requires_action`` at ``charge.refunded``, ``succeeded`` later."""
    with FakeStripeRefunds() as stripe:
        story = _Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            story.withdraw()
            refund = stripe.refunded(INTENT, 5000, status="requires_action")
            handle_stripe_charge_refunded(
                sender=None,
                event=story._event(
                    "charge.refunded",
                    {"id": "ch_1", "payment_intent": INTENT},
                ),
            )
            assert story.statement().status == S

            refund.status = "succeeded"
            handle_stripe_refund_made(
                sender=None,
                event=story._event(
                    "refund.updated",
                    {
                        "id": refund.id,
                        "payment_intent": INTENT,
                        "amount": refund.amount,
                        "currency": "eur",
                    },
                ),
            )

        assert story.statement().status == R


@pytest.mark.parametrize(
    ("spent", "paid"), [(0, 50), (30, 20)], ids=["unused", "partly spent"]
)
def test_what_staff_paid_is_lost_when_the_payment_is_reversed(
    spent, paid, django_capture_on_commit_callbacks
):
    with FakeStripeRefunds() as stripe:
        story = _Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            if spent:
                story.spend(spent)
            story.withdraw()
            story.staff_paid()
            story.dispute_lost()

        purchase = story.purchase_row()
        assert (purchase.refunded_by_staff, purchase.unrecovered_amount) == (
            Decimal(paid),
            Decimal(50),
        )


def test_a_failed_full_refund_with_no_statement_says_the_card_is_gone(
    django_capture_on_commit_callbacks,
):
    with FakeStripeRefunds() as stripe:
        story = _Story(stripe)
        with django_capture_on_commit_callbacks(execute=True):
            story.provider_refunds(50)
            story.refund_fails()

        assert story.purchase_row().status == GiftCardPurchaseStatus.CANCELED
        [alert] = [m for m in mail.outbox if "failed" in m.subject]
        assert (
            "The card was voided when the purchase was refunded in full"
            in alert.body
        )
