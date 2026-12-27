"""Offline settlement: money that is settled off the platform.

``OfflineSettlementService`` records a bank transfer a staff member
confirmed and the cash a courier collected on delivery.
"""

from __future__ import annotations

from enum import Enum

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from order.closed_unpaid import had_closed_unpaid
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import (
    OFFLINE_TRANSFER_PROVIDER,
)
from pay_way.enum.settlement import PaySettlement


class CashSettlement(Enum):
    """What a courier's proof that it collected cash did to the order
    (:meth:`OfflineSettlementService.settle_cod_payment`)."""

    #: The order was waiting for this money, and is paid.
    PAID = "paid"
    #: The order had closed unpaid: the money is on its ledger, owed back.
    AFTER_CLOSE = "after_close"
    #: Another collection had paid it: booked beside it, an overcharge.
    SECOND = "second"
    #: Nothing new: this collection is booked, or the order was paid with
    #: none on its ledger.
    KNOWN = "known"


class OfflineSettlementService:
    @classmethod
    @transaction.atomic
    def confirm_offline_payment(
        cls,
        order: Order,
        *,
        amount: Money,
        reference: str,
        confirmed_by: str,
        note: str = "",
    ) -> None:
        """Record that the money of a bank-transfer order (``PaySettlement.
        OFFLINE_TRANSFER``) arrived, on a staff member's word.

        An order's ``payment_status`` is never typed in (the admin form
        shows it read-only, since a form save once marked orders paid with
        no charge behind them), so this is the one door for money that is
        settled off the platform. It is narrow on purpose: only a
        bank-transfer order, only while its payment is PENDING, only for
        exactly what the order costs (a short or over payment is for the
        staff member to resolve first), and only with a reference (the
        bank's transaction id), which is also the ledger's idempotency key
        so one transfer cannot pay two orders. Online providers never come
        through here: their payments are recorded by the provider's own
        confirmed event.

        Written together, under the order lock: the ledger CHARGE, the
        payment status and the history entry saying who confirmed what
        and when. A PENDING order then moves to PROCESSING like any paid
        order (which fires ``order_paid``).
        """

        locked = Order.objects.select_for_update().get(pk=order.pk)
        pay_way = locked.pay_way
        if (
            pay_way is None
            or PaySettlement(pay_way.settlement)
            != PaySettlement.OFFLINE_TRANSFER
        ):
            raise PaymentError(
                _(
                    "Only a bank-transfer order can be confirmed paid by "
                    "hand. Online payments are recorded by the payment "
                    "provider."
                )
            )
        if locked.payment_status != PaymentStatus.PENDING:
            raise PaymentError(_("This order is not waiting for a payment."))
        reference = reference.strip()
        if not reference:
            raise PaymentError(
                _("Give the bank's transaction reference for the transfer.")
            )
        if amount.amount != locked.amount_due.amount:
            raise PaymentError(
                _("The order costs {due}; confirm exactly that amount.").format(
                    due=locked.amount_due
                )
            )
        previous = locked.payment_status
        _row, created = LedgerEntries.record_offline_collection(
            locked,
            amount=amount,
            reference=reference,
            description=f"Confirmed by {confirmed_by}: {note}",
        )
        if not created:
            raise PaymentError(
                _("This transfer reference is already recorded.")
            )
        LedgerEntries.mark_paid(
            locked, payment_method=OFFLINE_TRANSFER_PROVIDER
        )
        OrderHistory.log_payment_update(
            order=locked,
            previous_value={"payment_status": previous},
            new_value={
                "payment_status": PaymentStatus.COMPLETED,
                "provider": OFFLINE_TRANSFER_PROVIDER,
                "reference": reference,
                "amount": str(amount.amount),
                "confirmed_by": confirmed_by,
                "note": note,
            },
        )
        if locked.status == OrderStatus.PENDING:
            OrderLifecycleService.update_order_status(
                locked, OrderStatus.PROCESSING
            )
        order.refresh_from_db(
            fields=["status", "payment_status", "payment_method"]
        )

    @classmethod
    @transaction.atomic
    def settle_cod_payment(
        cls, order: Order, *, amount: Money, provider: str, reference: str
    ) -> CashSettlement:
        """Mark a cash-on-delivery order paid and record the collection.

        What a courier's COD evidence (ACS payout row, ACS "received
        outside" action, BoxNow ``delivered`` event) does to an order, in
        one place. The payment status and the ``COD_COLLECTION`` ledger row
        are one step: written together under the order lock or not at all,
        so a ledger insert that fails leaves the order PENDING and the next
        attempt (a payout retry) starts over. Written separately, a
        failure in between left the order COMPLETED with no ledger row, and
        that retry then skipped it for already being paid.

        The status is read under the lock, not taken from the caller's
        possibly stale *order*, so two callers racing for one order (the
        nightly payout reconcile and the staff action) settle it once.

        An order that closed unpaid stays closed, its payment too: what
        closing it undid (its sale in the turnover, a coupon's use) is not
        redone by money that comes later. The ledger holds the money, which is
        what a refund acts on. One that another collection paid gets the second
        row, which raises the overcharge alert. :meth:`cash_settlement` decides
        which it is.
        """
        locked = (
            Order.objects.select_for_update()
            .only("payment_status", "closed_unpaid_at")
            .get(pk=order.pk)
        )
        # What the ledger judges the money by (``had_closed_unpaid``).
        order.closed_unpaid_at = locked.closed_unpaid_at
        settlement = cls.cash_settlement(
            locked, amount=amount, provider=provider, reference=reference
        )
        if settlement is CashSettlement.KNOWN:
            return settlement
        LedgerEntries.record_cod_collection(
            order, amount=amount, provider=provider, reference=reference
        )
        if settlement is CashSettlement.PAID:
            LedgerEntries.mark_paid(order, payment_method=provider)
        return settlement

    @staticmethod
    def cash_settlement(
        order: Order, *, amount: Money, provider: str, reference: str
    ) -> CashSettlement:
        """What :meth:`settle_cod_payment` does with this cash to *order* as
        it stands; nothing is written.

        An order paid with no collection on its ledger (staff recorded the
        payment by hand, or it was paid online) is left as it is: this may be
        the very money that paid it. :meth:`is_unbooked_q` is this rule for a
        list.
        """
        if order.payment_status == PaymentStatus.PENDING:
            return CashSettlement.PAID
        collections = PaymentTransaction.objects.filter(
            order=order, kind=PaymentTransactionKind.COD_COLLECTION
        )
        if (
            amount.amount <= 0
            or collections.filter(
                provider=provider, provider_reference=reference
            ).exists()
        ):
            return CashSettlement.KNOWN
        if had_closed_unpaid(order):
            return CashSettlement.AFTER_CLOSE
        if collections.exists():
            return CashSettlement.SECOND
        return CashSettlement.KNOWN

    @staticmethod
    def is_unbooked_q(provider: str, number_field: str) -> Q:
        """Shipments whose cash, which *provider* collected under the number in
        their *number_field*, :meth:`settle_cod_payment` would book, as a ``Q``
        on a carrier's shipment."""
        collections = PaymentTransaction.objects.filter(
            order=OuterRef("order"), kind=PaymentTransactionKind.COD_COLLECTION
        )
        return ~Q(
            Exists(
                collections.filter(
                    provider=provider,
                    provider_reference=OuterRef(number_field),
                )
            )
        ) & (
            Q(order__payment_status=PaymentStatus.PENDING)
            | Q(order__closed_unpaid_at__isnull=False)
            | Q(Exists(collections))
        )
