"""Orders and claims the credit allocation tests build."""

from __future__ import annotations

import itertools
from decimal import ROUND_DOWN, Decimal

import stripe

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    Order,
    OrderItem,
    PaymentTransaction,
)
from order.models.refund_attempt import (
    RefundAttemptStatus,
)
from order.refunds.service import RefundService
from tests.utils.mydata_lifecycle import (
    eur,
    paid_receipt_order,
)
from tests.utils.stripe_refunds import FakeStripeRefunds
from user.factories import UserAccountFactory


def credit_gross(credit) -> dict[Decimal, Decimal]:
    return {
        Decimal(r["rate"]): Decimal(r["gross"]) for r in credit.vat_breakdown
    }


def mixed_order():
    return paid_receipt_order(lines=(("24", "60.00"), ("13", "40.00")))


def points_order(*, gift: str = "0.00"):
    """Goods of 100.00 at 24%, of which 10.00 was paid with 1000 loyalty
    points (a discount: the receipt holds only what was paid), *gift* by a
    gift card, the rest by card."""

    user = UserAccountFactory(num_addresses=0)
    card = Decimal("90.00") - Decimal(gift)
    order = paid_receipt_order(lines=(("24", "100.00"),), user=user)
    OrderItem.objects.filter(order=order).update(
        discount_allocation=eur("10.00")
    )
    Order.objects.filter(pk=order.pk).update(
        loyalty_discount=eur("10.00"),
        gift_card_amount=eur(gift),
        amount_due=eur(str(card)),
    )
    order.payment_transactions.update(amount=eur(str(card)))
    PointsTransaction.objects.create(
        user=user, points=1000, transaction_type=TransactionType.EARN
    )
    PointsTransaction.objects.create(
        user=user,
        points=-1000,
        transaction_type=TransactionType.REDEEM,
        reference_order=order,
    )
    if Decimal(gift) > 0:
        GiftCardTransaction.objects.create(
            gift_card=GiftCardFactory(initial_value=eur(gift)),
            kind=GiftCardTransactionKind.REDEEM,
            amount=-Decimal(gift),
            order=order,
        )
    order.refresh_from_db()
    return order


def duplicate_payment(order, amount="100.00"):
    """The customer paid again: the ledger holds *amount* more than the
    order is for."""

    return PaymentTransaction.objects.create(
        order=order,
        kind=PaymentTransactionKind.CHARGE,
        provider="stripe",
        provider_reference="pi_duplicate",
        amount=eur(amount),
    )


def pending_claim(order, amount):
    """A refund claim whose outcome is unknown: it stays PENDING."""
    with FakeStripeRefunds(fail_with=stripe.APIConnectionError("x")):
        RefundService.refund_order(order, amount=eur(amount))
    return order.refund_attempts.get(amount=amount)


def decline_claim(claim):
    claim.status = RefundAttemptStatus.DECLINED
    claim.save(update_fields=["status"])


ZERO = Decimal(0)
CENT = Decimal("0.01")
next_ref = itertools.count(1)


def as_money(x: Decimal):
    return eur(str(x))


def fraction_of(total: Decimal, f: float) -> Decimal:
    if total <= 0:
        return ZERO
    amt = (total * Decimal(str(f))).quantize(CENT, rounding=ROUND_DOWN)
    return max(amt, CENT) if amt <= total else total
