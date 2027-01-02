"""What follows a provider's reversal of a booked refund."""

from __future__ import annotations

from decimal import Decimal

from django.db.models import Exists, F, OuterRef, QuerySet, Sum
from django.db.models.functions import Coalesce
from django.utils.translation import gettext

from order.accounting.credit_allocation import records
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import (
    CreditAllocation,
    Invoice,
    OrderHistory,
    PaymentTransaction,
    RetailCredit,
)
from order.models.invoice import MyDataStatus
from order.models.refund_attempt import (
    RefundAttempt,
)
from order.payments.ledger_sums import ZERO


def reversed_of(refund: PaymentTransaction) -> Decimal:
    """What the provider reported failed of a booked refund, in all."""
    return PaymentTransaction.objects.filter(
        provider=refund.provider,
        provider_reference=refund.provider_reference,
        kind=PaymentTransactionKind.REFUND_REVERSAL,
    ).aggregate(total=Coalesce(Sum("amount"), ZERO))["total"]


def reversed_credits() -> QuerySet[RetailCredit]:
    """The credit documents of refunds a provider later reported failed:
    each stands (it records what was sent to AADE) until an accountant
    cancels it, so each is for someone to look at."""
    reversals = PaymentTransaction.objects.filter(
        kind=PaymentTransactionKind.REFUND_REVERSAL,
        provider=OuterRef("refund__provider"),
        provider_reference=OuterRef("refund__provider_reference"),
    )
    return (
        RetailCredit.objects.filter(refund__isnull=False)
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .filter(Exists(reversals))
        .order_by("pk")
    )


def free_reversed(refund: PaymentTransaction) -> None:
    """A provider reported a booked refund failed (in whole or in part):
    the money was never paid back, so its room on the receipt is free
    again, scaled by everything reversed so far. A credit document that
    was issued for the refund already stays, as the record of what was
    sent to AADE, and the order is told so an accountant can look at it.
    A refund the receipt netted (its money moved before the receipt) has no
    credit to cancel: the receipt itself is then short of the goods the
    customer kept, and the order and the store dashboard say so
    (:func:`blockers.understated_orders`). Not of a refund whose goods were
    sold again: no receipt of the sale the order is for now netted it."""
    attempt = RefundAttempt.objects.filter(refund=refund).first()
    source = (
        {"refund_attempt": attempt}
        if attempt is not None
        else {"refund": refund}
    )
    credit = (
        RetailCredit.objects.filter(refund=refund)
        .exclude(mydata_status=MyDataStatus.CANCELED)
        .first()
    )
    before = _goods_of(**source)
    first = CreditAllocation.objects.filter(**source).order_by("pk").first()
    # Scaled, a credit or not: the goods that came back are what the
    # provider really paid (``goods_returned``). A credit already issued
    # holds its room by its own document, not by this allocation. Not one of
    # a payment before the sale was put back: it holds no room any more, and
    # says what the months it was counted in took off.
    if first is None or first.sold_again_at is None:
        records.scale(
            max(Decimal(refund.amount.amount) - reversed_of(refund), ZERO),
            **source,
        )
    if credit is not None:
        OrderHistory.log_note(
            order=refund.order,
            note=gettext(
                "The provider reported refund %(reference)s failed after "
                "its credit document %(number)s was issued. The document "
                "stands until an accountant cancels it."
            )
            % {
                "reference": refund.provider_reference,
                "number": credit.credit_number,
            },
        )
        return
    invoice = Invoice.objects.of(refund.order)
    if (
        invoice is None
        or first is None
        or first.sold_again_at is not None
        or first.moved_at is None
        or first.moved_at >= invoice.created_at
    ):
        return
    freed = before - _goods_of(**source)
    if freed <= 0:
        return
    CreditAllocation.objects.filter(
        pk=CreditAllocation.objects.filter(**source)
        .order_by("pk")
        .values("pk")[:1]
    ).update(
        understated=F("understated") + freed,
        understated_acknowledged_at=None,
    )
    OrderHistory.log_note(
        order=refund.order,
        note=gettext(
            "The provider reported refund %(reference)s failed, but the "
            "receipt had already been issued net of it: the receipt is "
            "%(amount)s short of the goods the customer kept. An "
            "accountant has to correct it."
        )
        % {"reference": refund.provider_reference, "amount": freed},
    )


def _goods_of(**source) -> Decimal:
    """What one source holds of goods: its allocation and the part no
    credit could cover."""
    totals = CreditAllocation.objects.filter(**source).aggregate(
        amount=Coalesce(Sum("amount"), ZERO),
        uncovered=Coalesce(Sum("uncovered"), ZERO),
    )
    return Decimal(totals["amount"]) + Decimal(totals["uncovered"])
