"""What an order's books must say once everything that was paid is back, from
the money that came in and the money that went out alone.

It knows no rule about goods, duplicate payments, disputes or claims, so it
cannot share a mistake with the code or with ``oracle``, which restates the
rule. What it cannot judge it leaves to that one: an order that still holds
money, one whose customer kept disputed goods, and one with a refund that
failed (a document issued before the failure stands).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from giftcard.models import GiftCardTransaction
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    ChargebackDecision,
    CreditAllocation,
    Invoice,
    Order,
    PaymentTransaction,
    RetailCredit,
)
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.payments.ledger_sums import RECEIPT_KINDS
from tests.integration.order.credit_allocation.support import ZERO


def wrong_with_the_money(
    order: Order, price: Decimal, *, turnover: Decimal | None = None
) -> list[str]:
    """What the books of *order*, sold for *price* (gift card included), get
    wrong; *turnover* is what the report has left of it, when it was asked."""
    order = Order.objects.get(pk=order.pk)
    rows = list(
        PaymentTransaction.objects.filter(order=order).order_by(
            "created_at", "pk"
        )
    )
    if any(
        row.kind == PaymentTransactionKind.REFUND_REVERSAL for row in rows
    ) or (
        sum(row.kind == PaymentTransactionKind.CHARGEBACK for row in rows)
        != ChargebackDecision.objects.filter(
            chargeback__order=order, goods_returned=True
        ).count()
    ):
        return []
    closed = order.closed_unpaid_at is not None
    gift = Decimal(order.gift_card_amount.amount)
    received = paid_out = ZERO
    #: The cent a provider never captured, on the receipt or in the loss: what
    #: was missing the first time everything was back, whatever came later.
    short: Decimal | None = ZERO if closed else None
    decided_at = dict(
        ChargebackDecision.objects.filter(chargeback__order=order).values_list(
            "chargeback_id", "decided_at"
        )
    )
    for row in rows:
        amount = Decimal(row.amount.amount)
        if row.kind in RECEIPT_KINDS:
            received += amount
        else:
            paid_out += amount
        if short is None and paid_out >= received:
            short = max(price - gift - received, ZERO)

    def most_lost(moments: dict[int, datetime]) -> Decimal:
        """The most that had gone out beyond what had come in, each row at its
        own time or at the one *moments* gives it. A loss made good by money
        that came later stays shown until staff acknowledge it."""
        balance = most = ZERO
        for row in sorted(
            rows, key=lambda row: (moments.get(row.pk, row.created_at), row.pk)
        ):
            amount = Decimal(row.amount.amount)
            balance += -amount if row.kind in RECEIPT_KINDS else amount
            most = max(most, balance)
        return most

    wrong = []
    if order.overcharged_at is not None and received <= paid_out:
        wrong.append("staff are told to refund money that is not there")
    if paid_out < received or short is None:
        return wrong

    # What a gift card paid and still holds of the sale: a REDEEM is negative.
    kept = -sum(
        GiftCardTransaction.objects.filter(order=order).values_list(
            "amount", flat=True
        ),
        ZERO,
    )
    receipt = Invoice.objects.filter(order=order).first()
    credited = sum(
        (
            Decimal(credit.total.amount)
            for credit in RetailCredit.objects.filter(order=order).exclude(
                mydata_status=MyDataStatus.CANCELED
            )
        ),
        ZERO,
    )
    documents = (
        Decimal(receipt.total.amount) - credited if receipt else -credited
    )
    # Lines given back may be paid with money above the sale (a cent captured
    # over the price, a second payment): the gift card then keeps as much more.
    # No other refund may.
    by_lines = sum(
        (
            Decimal(attempt.amount.amount)
            for attempt in RefundAttempt.objects.filter(
                order=order,
                kind=RefundAttemptKind.PROVIDER,
                status=RefundAttemptStatus.SETTLED,
                request_id__isnull=False,
            )
        ),
        ZERO,
    )
    above = min(max(received + gift - price, ZERO), by_lines)
    if not max(kept - above, ZERO) <= documents <= kept + short:
        wrong.append(f"documents leave {documents} of a sale that kept {kept}")
    beyond = sum(
        CreditAllocation.objects.filter(
            order=order, moved_at__isnull=False
        ).values_list("uncovered", flat=True),
        ZERO,
    )
    # A dispute is judged when staff decide it: until then a refund may or may
    # not have been the one that found the money gone. A further payment can
    # bring the cent nobody had paid, and take it away again.
    # A claim is judged when it is made, before its money moves.
    claimed_at = dict(
        RefundAttempt.objects.filter(
            order=order, refund__isnull=False
        ).values_list("refund_id", "created_at")
    )
    lost = [
        most_lost(moments)
        for moments in ({}, decided_at, claimed_at, decided_at | claimed_at)
    ]
    if not min(lost) - short <= beyond <= max(lost) + short:
        wrong.append(f"{beyond} beyond the receipt, {lost} lost")
    if turnover is not None:
        left = ZERO if closed else documents - beyond
        if not left <= turnover <= left + short:
            wrong.append(f"turnover {turnover}, documents less loss {left}")
    return wrong
