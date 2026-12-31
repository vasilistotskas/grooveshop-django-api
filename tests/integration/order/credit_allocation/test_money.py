"""Random orders judged by the money alone (``money``): more may go out than
came in, and an order may have closed unpaid before its money arrived.

``CREDIT_INVARIANT_SEEDS=0-999`` runs more seeds, as in ``test_invariants``.
"""

from __future__ import annotations

import random
from decimal import Decimal

import pytest
import stripe
from django.utils import timezone

from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models import Invoice, Order
from order.models.refund_attempt import RefundAttempt
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.refunds import refund_reconciliation
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.reporting import turnover
from order.tasks.mydata import send_invoice_to_mydata
from order.tasks.periodic import allocate_credit_sources
from order.tasks.receipts import generate_order_invoice
from order.vat_snapshot import write_vat_lines
from tests.integration.order.credit_allocation.events import invariant_seeds
from tests.integration.order.credit_allocation.money import (
    wrong_with_the_money,
)
from tests.integration.order.credit_allocation.support import (
    CENT,
    as_money,
    next_ref,
)
from tests.utils.mydata import FakeAade, mydata_enabled
from tests.utils.mydata_lifecycle import mark_shipped, paid_receipt_order
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]

PRICE = Decimal("100.00")
LINES = (("24", "60.00"), ("13", "40.00"))
CLOSED, CLOSED_AND_CREDITED = "closed", "closed and credited"
#: What was captured, or how the order closed with nothing paid.
STARTS = (PRICE, PRICE + CENT, PRICE - CENT, CLOSED, CLOSED_AND_CREDITED)
EVENTS = (
    "pay",
    "refund",
    "refund",
    "claim",
    "settle",
    "decline",
    "dispute",
    "dispute",
    "decide",
    "receipt",
)


class Play:
    def __init__(self, seed: int, stripe_refunds: FakeStripeRefunds):
        self.random = random.Random(f"money-{seed}")
        self.stripe = stripe_refunds
        self.staff = UserAccountFactory(is_staff=True, is_superuser=True)
        self.start = STARTS[seed % len(STARTS)]
        self.log: list[str] = [str(self.start)]
        closed = isinstance(self.start, str)
        self.order = paid_receipt_order(lines=LINES, paid_online=not closed)
        write_vat_lines(self.order)
        if not isinstance(self.start, str):
            self.order.payment_transactions.update(amount=as_money(self.start))
            return
        self.receipt()
        OrderLifecycleService.update_order_status(
            self.fresh(), OrderStatus.RETURNED
        )
        if self.start == CLOSED_AND_CREDITED:
            create_pending_credits(self.order.pk)
        self.pay()

    def fresh(self) -> Order:
        self.order.refresh_from_db()
        return self.order

    def charges(self):
        return list(
            self.order.payment_transactions.filter(
                kind=PaymentTransactionKind.CHARGE
            ).order_by("pk")
        )

    def claims(self):
        return list(RefundAttempt.objects.live().filter(order=self.order))

    # -- events ------------------------------------------------------------
    def pay(self) -> None:
        amount = self.random.choice((PRICE, PRICE, PRICE / 2, CENT))
        LedgerEntries.record_charge(
            self.fresh(),
            amount=as_money(amount),
            provider="stripe",
            reference=f"pi_money_{next(next_ref)}",
        )
        self.log.append(f"pay {amount}")

    def refund(self) -> None:
        """The provider reports a refund nobody claimed, also of money that a
        dispute took back meanwhile."""
        charge = self.random.choice(self.charges())
        whole = Decimal(charge.amount.amount) - PaymentLedger.refunded_on(
            charge
        )
        if whole > 0:
            self.book(charge, self.random.choice((whole, self.part(whole))))

    def book(self, charge, amount: Decimal) -> None:
        RefundBooking.book_refund(
            self.fresh(),
            charge=charge,
            amount=as_money(amount),
            reference=f"re_money_{next(next_ref)}",
        )
        self.log.append(f"refund {amount} of {charge.amount.amount}")

    def part(self, whole: Decimal) -> Decimal:
        return max(
            (whole * self.random.randint(1, 99) / 100).quantize(CENT), CENT
        )

    def claim(self) -> None:
        room = PaymentLedger.refundable(self.fresh())
        if room <= 0:
            return
        amount = self.random.choice((room, self.part(room)))
        self.stripe.fail_with = stripe.APIConnectionError("x")
        try:
            RefundService.refund_order(self.order, amount=as_money(amount))
            self.log.append(f"claim {amount}")
        except PaymentError as refused:
            self.log.append(f"claim {amount} refused: {refused}")
        finally:
            self.stripe.fail_with = None

    def settle(self) -> None:
        for claim in self.claims()[:1]:
            RefundBooking.book_share(
                self.fresh(),
                claim,
                claim.amount,
                f"re_money_{next(next_ref)}",
                claim.reason,
            )
            self.log.append(f"settle {claim.amount.amount}")

    def decline(self) -> None:
        for claim in self.claims()[:1]:
            refund_reconciliation._decline(claim, "declined")
            self.log.append(f"decline {claim.amount.amount}")

    def dispute(self) -> None:
        charge = self.random.choice(self.charges())
        left = PaymentLedger.left_on(charge)
        if left <= 0:
            return
        amount = self.random.choice((left, self.part(left)))
        LedgerEntries.record_chargeback(
            self.fresh(),
            charge=charge,
            amount=as_money(amount),
            reference=f"dp_money_{next(next_ref)}",
        )
        self.log.append(f"dispute {amount} of {charge.amount.amount}")

    def decide(self) -> None:
        if PaymentLedger.charged_back(self.order) > 0:
            decide_chargebacks(
                self.order.pk, goods_returned=True, user=self.staff
            )
            self.log.append("decide")

    def receipt(self) -> None:
        if Invoice.objects.filter(order=self.order).exists():
            return
        Order.objects.filter(pk=self.order.pk).update(shipped_at=timezone.now())
        mark_shipped(self.order)
        generate_order_invoice(self.order.pk)
        if Invoice.objects.filter(order=self.order).exists():
            send_invoice_to_mydata(self.order.pk)
        self.log.append("receipt")

    # -- the end -----------------------------------------------------------
    def give_the_rest_back(self) -> None:
        left = (
            PaymentLedger.captured(self.order)
            - PaymentLedger.refunded(self.order)
            - PaymentLedger.charged_back(self.order)
        )
        if left > 0:
            self.book(self.charges()[-1], left)

    def finish(self) -> list[str]:
        while self.claims():
            self.random.choice((self.settle, self.decline))()
        allocate_credit_sources()
        last = [self.give_the_rest_back, self.decide, self.receipt]
        self.random.shuffle(last)
        for step in last:
            step()
        allocate_credit_sources()
        create_pending_credits(self.order.pk)
        today = timezone.localdate()
        return wrong_with_the_money(
            self.order,
            PRICE,
            turnover=turnover.total(turnover.figures(today, today, None)).gross,
        )


#: Of the first 400, these fifty hold the most that a wrong rule gets wrong.
CI_SEEDS = "60-109"


@pytest.mark.parametrize("seed", invariant_seeds(CI_SEEDS))
def test_the_books_agree_with_the_money(seed):
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as stripe_refunds,
    ):
        play = Play(seed, stripe_refunds)
        for event in play.random.choices(EVENTS, k=play.random.randint(2, 8)):
            getattr(play, event)()
        wrong = play.finish()

    assert wrong == [], "\n  ".join([f"seed {seed}", *play.log])
