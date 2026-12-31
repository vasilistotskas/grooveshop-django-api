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
from order.models import ChargebackDecision, Invoice, Order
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
from tests.integration.order.credit_allocation.events import (
    build_order,
    invariant_seeds,
)
from tests.integration.order.credit_allocation.money import (
    wrong_with_the_money,
)
from tests.integration.order.credit_allocation.support import (
    CENT,
    ZERO,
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
#: What a gift card paid of the price; the rest was captured.
GIFT_CARDS = {
    "gift card 20": Decimal(20),
    "gift card 50": Decimal(50),
    "gift card 80": Decimal(80),
}
CLOSED, CLOSED_AND_CREDITED = "closed", "closed and credited"
#: What was captured, or how the order closed with nothing paid.
STARTS = (
    PRICE,
    PRICE + CENT,
    PRICE - CENT,
    CLOSED,
    CLOSED_AND_CREDITED,
    *GIFT_CARDS,
)
#: Weighted to the orders that lose money: a dispute or a refund the provider
#: reports of money that is claimed, or gone, already.
EVENTS = {
    "pay": 3,
    "refund": 4,
    "claim": 4,
    "staff_refund": 2,
    "lines": 1,
    "settle": 1,
    "decline": 1,
    "dispute": 5,
    "decide": 2,
    "keep": 1,
    "receipt": 2,
}


class Play:
    def __init__(self, seed: int, stripe_refunds: FakeStripeRefunds):
        self.random = random.Random(f"money-{seed}")
        self.stripe = stripe_refunds
        self.user = UserAccountFactory(is_staff=True, is_superuser=True)
        self.start = STARTS[seed % len(STARTS)]
        self.log: list[str] = [str(self.start)]
        self.wrong: list[str] = []
        if self.start in GIFT_CARDS:
            self.order = build_order(
                [(rate, gross, 1) for rate, gross in LINES],
                ZERO,
                GIFT_CARDS[self.start],
                ZERO,
            )
            write_vat_lines(self.order)
            return
        self.order = paid_receipt_order(
            lines=LINES, paid_online=not isinstance(self.start, str)
        )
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
        amount = self.random.choice((PRICE, PRICE / 2, PRICE / 5, CENT))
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
        """A refund by staff that Stripe does not answer."""
        self.stripe.fail_with = stripe.APIConnectionError("x")
        try:
            self.staff_refund()
        finally:
            self.stripe.fail_with = None

    def staff_refund(self) -> None:
        room = PaymentLedger.refundable(self.fresh())
        if room > 0:
            amount = self.random.choice((room, self.part(room)))
            self.ask(f"staff refund {amount}", amount=as_money(amount))

    def lines(self) -> None:
        self.fresh()
        line = self.random.choice(list(self.order.items.order_by("pk")))
        self.ask(
            f"refund of the line of {line.price.amount}",
            lines=[(line, 1)],
            include_shipping=False,
        )

    def ask(self, what: str, **refund) -> None:
        """Staff ask for a refund. What it would pay out beyond everything that
        came in is refused, whatever staff decided of the disputes; nothing
        is refused for that while no payment went back twice."""
        lost = self.lost()
        try:
            result = RefundService.refund_order(self.order, **refund)
            self.log.append(f"{what}: {result.refunded.amount}")
        except PaymentError as refused:
            self.log.append(f"{what} refused: {refused}")
            if "would pay out more" in str(refused) and all(
                PaymentLedger.left_on(charge) >= 0 for charge in self.charges()
            ):
                self.wrong.append(f"{what}: an ordinary refund was refused")
        if self.lost() > lost:
            self.wrong.append(f"{what}: staff paid out a loss")

    def lost(self) -> Decimal:
        """What went out, or is claimed to, beyond what came in."""
        return max(
            PaymentLedger.refunded(self.order)
            + PaymentLedger.charged_back(self.order)
            + sum((claim.amount.amount for claim in self.claims()), ZERO)
            - PaymentLedger.captured(self.order),
            ZERO,
        )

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

    def keep(self) -> None:
        """Staff say the customer kept the goods; until the end, when every
        dispute is decided the other way."""
        if not ChargebackDecision.objects.filter(
            chargeback__order=self.order, goods_returned=True
        ).exists():
            self.decide(returned=False)

    def decide(self, *, returned: bool = True) -> None:
        if PaymentLedger.charged_back(self.order) > 0:
            decide_chargebacks(
                self.order.pk, goods_returned=returned, user=self.user
            )
            self.log.append(f"decide goods_returned={returned}")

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
        return self.wrong + wrong_with_the_money(
            self.order,
            PRICE,
            turnover=turnover.total(turnover.figures(today, today, None)).gross,
        )


#: Fifty that hold several orders a rule that forgets a claim gets wrong.
CI_SEEDS = "30-79"


@pytest.mark.parametrize("seed", invariant_seeds(CI_SEEDS))
def test_the_books_agree_with_the_money(seed):
    with (
        mydata_enabled(auto_submit=False),
        FakeAade(),
        FakeStripeRefunds() as stripe_refunds,
    ):
        play = Play(seed, stripe_refunds)
        for event in play.random.choices(
            list(EVENTS), list(EVENTS.values()), k=play.random.randint(3, 8)
        ):
            getattr(play, event)()
        wrong = play.finish()

    assert wrong == [], "\n  ".join([f"seed {seed}", *play.log])
