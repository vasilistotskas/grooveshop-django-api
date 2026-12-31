"""The seeds, the event sequence each makes and the order it runs on."""

from __future__ import annotations

import os
import random
from decimal import Decimal

from giftcard.factories import GiftCardFactory
from giftcard.models import GiftCardTransaction, GiftCardTransactionKind
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.models import (
    Order,
    OrderItem,
    PaymentTransaction,
)
from tests.integration.order.credit_allocation.support import (
    ZERO,
    as_money,
    fraction_of,
    next_ref,
)
from tests.utils.mydata_lifecycle import (
    paid_receipt_order,
)
from user.factories import UserAccountFactory

#: The seeds CI runs (about two minutes: the suite keeps a file on one
#: worker). More run locally: see ``test_invariants``.
CI_SEEDS = "0-29"


def invariant_seeds(in_ci: str = CI_SEEDS) -> list[int]:
    spec = os.environ.get("CREDIT_INVARIANT_SEEDS", in_ci)
    seeds: list[int] = []
    for part in spec.split(","):
        first, _, last = part.partition("-")
        seeds.extend(range(int(first), int(last or first) + 1))
    return seeds


EVENTS = [
    "dup",
    "receipt",
    "refund",
    "refund",
    "refund_timeout",
    "refund_timeout",
    "refund_lost",
    "refund_full",
    "lines",
    "lines",
    "lines_timeout",
    "lines_lost",
    "retry_lines",
    "settle_rec",
    "settle_wh",
    "settle_staff",
    "decline",
    "decline_staff",
    "dashboard",
    "dashboard",
    "reversal",
    "chargeback",
    "decide",
    "credits",
]


def gen(seed: int):
    """The order and the events of one seed, all from its number."""
    rnd = random.Random(seed)
    lines = [("24", Decimal(rnd.randint(2000, 20000)) / 100)]
    if rnd.random() < 0.5:
        lines.append(("13", Decimal(rnd.randint(1000, 20000)) / 100))
    points = gift = ZERO
    if rnd.random() < 0.35:
        # Part of the first line paid with points (a discount, not
        # payment), part of the rest with a gift card (payment).
        points = Decimal(rnd.randint(100, int(lines[0][1] * 50))) / 100
        total = sum((g for _r, g in lines), ZERO) - points
        if rnd.random() < 0.6:
            gift = fraction_of(total / 2, rnd.random())
    seq = [
        (rnd.choice(EVENTS), round(rnd.random(), 4), round(rnd.random(), 4))
        for _ in range(rnd.randint(3, 9))
    ]
    final = [round(rnd.random(), 4) for _ in range(12)]
    # Drawn last, so the draws above keep their meaning: units per line
    # (only where the gross splits to the cent) and a shipping charge.
    shape = random.Random(f"shape-{seed}")
    out = []
    for rate, gross in lines:
        units = shape.choice((1, 1, 2, 3, 4))
        if (gross * 100) % units:
            units = 1
        out.append((rate, f"{gross:.2f}", units))
    shipping = (
        Decimal(shape.randint(100, 1500)) / 100
        if shape.random() < 0.4
        else ZERO
    )
    return tuple(out), points, gift, shipping, seq, final


def build_order(
    lines, points: Decimal, gift: Decimal, shipping: Decimal
) -> Order:
    """A receipt order of *lines* (rate, gross, units) and *shipping*, with
    *points* of its first line paid by loyalty points and *gift* by a gift
    card; the card paid the rest and is the ledger's one charge."""
    user = UserAccountFactory(num_addresses=0)
    order = paid_receipt_order(
        lines=tuple((r, g) for r, g, _u in lines),
        shipping=f"{shipping:.2f}",
        user=user,
    )
    for (_r, gross, units), item in zip(
        lines, OrderItem.objects.filter(order=order).order_by("pk"), strict=True
    ):
        if units > 1:
            OrderItem.objects.filter(pk=item.pk).update(
                quantity=units, price=as_money(Decimal(gross) / units)
            )
    if points or gift:
        card = (
            sum((Decimal(g) for _r, g, _u in lines), ZERO)
            + shipping
            - points
            - gift
        )
        item = OrderItem.objects.filter(order=order).order_by("pk").first()
        assert item is not None
        OrderItem.objects.filter(pk=item.pk).update(
            discount_allocation=as_money(points)
        )
        Order.objects.filter(pk=order.pk).update(
            loyalty_discount=as_money(points),
            gift_card_amount=as_money(gift),
            amount_due=as_money(card),
        )
        order.payment_transactions.update(amount=as_money(card))
        if points:
            PointsTransaction.objects.create(
                user=user, points=10_000, transaction_type=TransactionType.EARN
            )
            PointsTransaction.objects.create(
                user=user,
                points=-int(points * 100),
                transaction_type=TransactionType.REDEEM,
                reference_order=order,
            )
        if gift:
            GiftCardTransaction.objects.create(
                gift_card=GiftCardFactory(initial_value=as_money(gift)),
                kind=GiftCardTransactionKind.REDEEM,
                amount=-gift,
                order=order,
            )
    pi = f"pi_inv_{next(next_ref)}"
    PaymentTransaction.objects.filter(order=order).update(provider_reference=pi)
    Order.objects.filter(pk=order.pk).update(payment_id=pi)
    order.refresh_from_db()
    return order
