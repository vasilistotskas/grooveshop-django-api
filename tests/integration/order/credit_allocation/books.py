"""What becomes of an order's money, by the ways it really goes, and what its books
say then: for ``test_a_cent_off`` and ``test_losses``."""

from __future__ import annotations

from decimal import Decimal
from typing import NamedTuple

from django.utils import timezone

from order.accounting.chargebacks import decide_chargebacks
from order.accounting.credit_allocation import blockers as credit_blockers
from order.accounting.credit_documents import create_pending_credits
from order.enum.payment_transaction import PaymentTransactionKind
from order.models import Invoice, Order
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import PaymentLedger
from order.refunds.booking import RefundBooking
from order.refunds.service import RefundService
from order.reporting import turnover
from order.tasks.mydata import send_invoice_to_mydata
from order.tasks.receipts import generate_order_invoice
from order.vat_snapshot import write_vat_lines
from tests.integration.order.credit_allocation.support import (
    duplicate_payment,
)
from tests.utils.mydata_lifecycle import (
    credits_of,
    eur,
    mark_shipped,
    paid_receipt_order,
)

#: What was captured for an order of 100.00.
PAID = {
    "exact": ("100.00",),
    "over": ("100.01",),
    "short": ("99.99",),
    "twice": ("100.00", "100.00"),
}


class Books(NamedTuple):
    #: ``None``: the order has none.
    receipt: str | None
    credits: list[str]
    beyond: str = "0.00"
    turnover: str = "0.00"
    #: Staff are told to refund the excess.
    paid_too_much: bool = False


def sold(paid: tuple[str, ...], order: Order | None = None) -> Order:
    order = order or paid_receipt_order()
    write_vat_lines(order)
    order.payment_transactions.update(amount=eur(paid[0]))
    for amount in paid[1:]:
        duplicate_payment(order, amount)
    return order


def issue_receipt(order: Order) -> None:
    Order.objects.filter(pk=order.pk).update(shipped_at=timezone.now())
    mark_shipped(order)
    generate_order_invoice(order.pk)
    if Invoice.objects.filter(order=order).exists():
        send_invoice_to_mydata(order.pk)


def staff_refund(order: Order, amount: str | None = None) -> None:
    order.refresh_from_db()
    RefundService.refund_order(order, amount=eur(amount) if amount else None)


def dispute(order: Order, staff, *, returned: bool, last: int = 0) -> None:
    """The customer's bank takes back what is left of each payment (or of the
    *last* so many), and staff say whether the goods came back."""
    charges = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    ).order_by("pk")
    for charge in list(charges)[-last:]:
        left = PaymentLedger.left_on(charge)
        if left > 0:
            LedgerEntries.record_chargeback(
                order,
                charge=charge,
                amount=eur(str(left)),
                reference=f"dp_{charge.pk}",
            )
    decide_chargebacks(order.pk, goods_returned=returned, user=staff)


def books_of(order: Order) -> Books:
    create_pending_credits(order.pk)
    order.refresh_from_db()
    receipt = Invoice.objects.filter(order=order).first()
    today = timezone.localdate()
    beyond = credit_blockers.beyond_receipt_orders().filter(order=order)
    return Books(
        receipt=str(receipt.total.amount) if receipt else None,
        credits=[str(credit.total.amount) for credit in credits_of(order)],
        beyond=str(sum((row.uncovered for row in beyond), Decimal("0.00"))),
        turnover=str(
            turnover.total(turnover.figures(today, today, None)).gross
        ),
        paid_too_much=order.overcharged_at is not None,
    )


def the_provider_refunds(order: Order, amount: str = "100.00") -> None:
    """The provider reports a refund of the last payment that nobody claimed."""
    charge = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    ).latest("pk")
    RefundBooking.book_refund(
        order,
        charge=charge,
        amount=eur(amount),
        reference=f"re_{order.payment_transactions.count()}",
    )


def the_bank_takes_it(order: Order) -> None:
    charge = order.payment_transactions.filter(
        kind=PaymentTransactionKind.CHARGE
    ).latest("pk")
    LedgerEntries.record_chargeback(
        order, charge=charge, amount=charge.amount, reference="dp_late"
    )


def staff_say_returned(order: Order, staff) -> None:
    decide_chargebacks(order.pk, goods_returned=True, user=staff)


def pay(order: Order, amount: str = "100.00") -> None:
    """Another payment of *order* arrives."""
    LedgerEntries.record_charge(
        order,
        amount=eur(amount),
        provider="stripe",
        reference=f"pi_late_{order.payment_transactions.count()}",
    )
