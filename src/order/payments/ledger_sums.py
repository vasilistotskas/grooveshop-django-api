"""The sums every part of the payment ledger reads its rows with.

The shared floor of ``payment_ledger``, ``stored_value``, ``overcharge`` and
``ledger_entries``: none of them may import another to reach these.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import NamedTuple, Self

from django.db.models import (
    Case,
    DecimalField,
    F,
    Q,
    QuerySet,
    Sum,
    When,
)
from django.db.models.functions import Coalesce

from order.enum.payment_transaction import PaymentTransactionKind
from order.models.payment_transaction import PaymentTransaction
lazy from order.models.refund_attempt import RefundAttempt

ZERO = Decimal(0)
AMOUNT = DecimalField(max_digits=11, decimal_places=2)

#: The rows that put money into the ledger and can be paid back out of it.
RECEIPT_KINDS = (
    PaymentTransactionKind.CHARGE,
    PaymentTransactionKind.COD_COLLECTION,
    PaymentTransactionKind.OFFLINE_COLLECTION,
)


class Cut(NamedTuple):
    """The moment a source of credit is judged at: the ledger as it stood just
    before it. Rows are ordered by creation, ties by id (*pk*, the row the cut
    is at). A staff decision is at no row, so none of its own moment is before
    it."""

    moment: datetime
    pk: int = 0

    @classmethod
    def at(cls, row: PaymentTransaction) -> Self:
        return cls(row.created_at, row.pk)

    def earlier(self, prefix: str = "") -> Q:
        """The ledger rows before the cut; *prefix* reaches the row from a
        related model (``"chargeback__"``)."""
        return Q(**{f"{prefix}created_at__lt": self.moment}) | Q(
            **{f"{prefix}created_at": self.moment, f"{prefix}pk__lt": self.pk}
        )


def rows_total(
    rows: QuerySet[PaymentTransaction] | QuerySet[RefundAttempt],
) -> Decimal:
    return rows.aggregate(
        total=Coalesce(Sum("amount", output_field=AMOUNT), ZERO)
    )["total"]


def taken_out(prefix: str = ""):
    """The signed sum of the rows that took money out of a payment: a
    refund or a chargeback takes it out, a refund reversal (a refund the
    provider reported failed) gives it back."""
    amount = f"{prefix}amount"
    return Coalesce(
        Sum(
            Case(
                When(
                    **{f"{prefix}kind": PaymentTransactionKind.REFUND_REVERSAL},
                    then=-F(amount),
                ),
                default=F(amount),
                output_field=AMOUNT,
            )
        ),
        ZERO,
    )
