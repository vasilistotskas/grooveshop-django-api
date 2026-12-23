"""Offline settlement: money that is settled off the platform.

``OfflineSettlementService`` records a bank transfer a staff member
confirmed and the cash a courier collected on delivery.
"""

from __future__ import annotations

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from order.enum.status import OrderStatus, PaymentStatus
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.payments.ledger_entries import LedgerEntries
from order.payments.payment_ledger import (
    OFFLINE_TRANSFER_PROVIDER,
    PaymentLedger,
)
from pay_way.enum.settlement import PaySettlement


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
        locked.mark_as_paid(payment_method=OFFLINE_TRANSFER_PROVIDER)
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
        order.payment_status = locked.payment_status
        order.payment_method = locked.payment_method
        if locked.status == OrderStatus.PENDING:
            OrderLifecycleService.update_order_status(
                locked, OrderStatus.PROCESSING
            )
            order.status = locked.status

    @classmethod
    @transaction.atomic
    def settle_cod_payment(
        cls, order: Order, *, amount: Money, provider: str, reference: str
    ) -> bool:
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
        Returns ``True`` only for the call that settled it, and the caller
        then runs what follows a payment (``order_paid``, the auto-advance
        to COMPLETED); ``False`` when the order was not PENDING.
        """
        payment_status = (
            Order.objects.select_for_update()
            .values_list("payment_status", flat=True)
            .get(pk=order.pk)
        )
        if payment_status != PaymentStatus.PENDING:
            return False
        order.mark_as_paid(payment_method=provider)
        LedgerEntries.record_cod_collection(
            order, amount=amount, provider=provider, reference=reference
        )
        # A gift card or points given back before the courier paid out: the
        # order is paid and partly refunded.
        settled = PaymentLedger.refund_status(order)
        if settled != order.payment_status:
            order.payment_status = settled
            order.save(update_fields=["payment_status"])
        return True
