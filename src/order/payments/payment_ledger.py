"""The payment ledger: what providers moved for an order, and what follows.

``PaymentTransaction`` rows are the only record of the money received for
an order (a provider's CHARGE, a courier's COD_COLLECTION) and the money
refunded from it and the money a lost dispute took back (a CHARGEBACK).
Everything else is read from them: how much can still be refunded, which
payment a refund goes against, and whether ``Order.payment_status`` is
REFUNDED or PARTIALLY_REFUNDED (:meth:`PaymentLedger.refund_status`, the
one place that decides it, for the in-app refund, the
Stripe refund webhook and the Viva reversal webhook alike). A
chargeback lowers what is refundable but never moves ``payment_status``:
the money is already gone, it was not paid back.

The ledger is five modules. This one reads (``PaymentLedger``: what was
captured, refunded, charged back and can still be refunded);
``ledger_entries`` writes the rows, ``overcharge`` reads what an order holds
above what it is for, ``stored_value`` reads what gift cards and points paid,
and ``ledger_sums`` holds the sums they share.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from django.db.models import (
    Sum,
)
from djmoney.money import Money

from order.enum.payment_transaction import (
    PaymentTransactionKind,
)
from order.enum.status import CHARGED_PAYMENT_STATUSES, PaymentStatus
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.payments import payment as payment_module
from order.payments.ledger_sums import (
    AMOUNT,
    RECEIPT_KINDS,
    ZERO,
    rows_total,
    taken_out,
)
from order.payments.stored_value import StoredValues

#: What a provider may differ from the order's total by (rounding on its
#: side) before a confirmed charge is treated as not matching the order, and
#: before staff are told that the customer paid too much. What a refund owes
#: is worked out to the cent (``Overcharge.excess_held``).
PAYMENT_AMOUNT_TOLERANCE = Decimal("0.01")

#: The provider code of money a staff member confirmed arrived by bank
#: transfer (``OfflineSettlementService.confirm_offline_payment``). Not a registered
#: payment provider, so nothing can mistake it for one.
OFFLINE_TRANSFER_PROVIDER = "bank_transfer"

#: The provider code of cash that a courier company the platform does not talk
#: to collected on delivery, on a staff member's word
#: (``OfflineSettlementService.confirm_offline_payment``). Never a carrier's
#: own code: its proof is of its own parcels.
OTHER_COURIER_PROVIDER = "other_courier"

#: Who moved the money of a refund the merchant made themselves, outside any
#: payment provider (a bank transfer, cash handed over). Not a registered
#: provider code, so nothing can mistake it for one.
MANUAL_REFUND_PROVIDER = "manual"

#: The longest "how was it paid back" reference accepted; the ledger prefixes
#: it with the order and the collection it refunds.
REPAYMENT_REFERENCE_MAX_LENGTH = 100

#: Payment statuses of an order money is still held for, and so one whose
#: capture a refund may have to read from the provider.
_HELD_PAYMENT_STATUSES = frozenset(
    {PaymentStatus.COMPLETED, PaymentStatus.PARTIALLY_REFUNDED}
)


class ChargeBalance(NamedTuple):
    """A payment and how much of it can still be refunded."""

    charge: PaymentTransaction
    refundable: Decimal


def is_cash_collection(row: PaymentTransaction) -> bool:
    """Money no payment provider moved (cash a courier collected, a bank
    transfer a staff member confirmed): there is no provider to refund it
    through, so the merchant pays it back themselves."""
    return row.kind in (
        PaymentTransactionKind.COD_COLLECTION,
        PaymentTransactionKind.OFFLINE_COLLECTION,
    )


class PaymentLedger:
    @staticmethod
    def captured(order: Order) -> Decimal:
        """What was received for *order*: what providers captured and what
        couriers collected in cash."""
        return rows_total(
            PaymentTransaction.objects.filter(
                order=order, kind__in=RECEIPT_KINDS
            )
        )

    @staticmethod
    def captured_by_order(orders: Collection[Order]) -> dict[int, Decimal]:
        """:meth:`captured` of each of *orders* that received anything, in one
        query."""
        return dict(
            PaymentTransaction.objects.filter(
                order__in=orders, kind__in=RECEIPT_KINDS
            )
            .order_by()
            .values_list("order")
            .annotate(total=Sum("amount", output_field=AMOUNT))
        )

    @staticmethod
    def refunded(order: Order, *, before: datetime | None = None) -> Decimal:
        """What was paid back out of *order*'s payments, by a provider or
        by the merchant, less refunds a provider reported failed. With
        *before*, only the rows recorded before that moment."""
        rows = PaymentTransaction.objects.filter(
            order=order,
            kind__in=(
                PaymentTransactionKind.REFUND,
                PaymentTransactionKind.REFUND_REVERSAL,
            ),
        )
        if before is not None:
            rows = rows.filter(created_at__lt=before)
        return rows.aggregate(total=taken_out())["total"]

    @staticmethod
    def charged_back(order: Order) -> Decimal:
        """What card networks took back out of *order*'s payments after a
        lost dispute."""
        return rows_total(
            PaymentTransaction.objects.filter(
                order=order, kind=PaymentTransactionKind.CHARGEBACK
            )
        )

    @staticmethod
    def chargebacks_returned(
        order: Order, *, before: datetime | None = None
    ) -> Decimal:
        """What lost disputes took back on *order* where staff decided the
        goods came back (``ChargebackDecision``): the part of a chargeback
        that reverses the sale, as a refund does. With *before*, only the
        decisions made before that moment."""
        rows = PaymentTransaction.objects.filter(
            order=order,
            kind=PaymentTransactionKind.CHARGEBACK,
            decision__goods_returned=True,
        )
        if before is not None:
            rows = rows.filter(decision__decided_at__lt=before)
        return rows_total(rows)

    @staticmethod
    def dispute_open(order: Order, metadata: dict | None) -> bool:
        """Whether a cardholder dispute against *order*'s payment is open,
        from the ``disputed`` / ``dispute_id`` / ``dispute_status`` flags
        the provider handlers keep in ``Order.metadata`` (*metadata* is
        passed in so a caller holding the order lock reads it fresh).

        Stripe ("you can't issue a refund on a disputed charge until your
        customer's card issuer decides in your favor",
        docs.stripe.com/disputes/withdrawing) and Viva (a disputed payment
        cannot be refunded by the merchant) both refuse a refund meanwhile.
        An inquiry (``warning_*``) is not a dispute: Stripe lets the
        merchant refund it to resolve it. A dispute that closed against the
        merchant is no longer open: its CHARGEBACK row, keyed on the
        dispute id, says so.
        """
        metadata = metadata or {}
        dispute_id = metadata.get("dispute_id")
        if not metadata.get("disputed") or not dispute_id:
            return False
        if str(metadata.get("dispute_status", "")).startswith("warning_"):
            return False
        return not PaymentTransaction.objects.filter(
            order=order,
            kind=PaymentTransactionKind.CHARGEBACK,
            provider_reference=dispute_id,
        ).exists()

    @classmethod
    def fully_returned(cls, order: Order) -> bool:
        """Whether refunds and chargebacks together cover everything that
        was received for *order*. The one place that decides it, for what
        hangs off the order's total (the loyalty points)."""
        captured = cls.captured(order)
        return (
            captured > 0
            and cls.refunded(order) + cls.charged_back(order) >= captured
        )

    @staticmethod
    def refunded_on(charge: PaymentTransaction) -> Decimal:
        """What has been refunded out of this one payment (a chargeback is
        not a refund),
        less refunds Stripe reported failed."""
        return charge.refunds.filter(
            kind__in=(
                PaymentTransactionKind.REFUND,
                PaymentTransactionKind.REFUND_REVERSAL,
            )
        ).aggregate(total=taken_out())["total"]

    @classmethod
    def balances(cls, order: Order) -> list[ChargeBalance]:
        """Every payment of *order* with money left in it, oldest first: a
        provider's CHARGE or a courier's COD_COLLECTION. Money a chargeback
        took back, and money a PENDING refund attempt holds, is not left in
        it."""
        charges = (
            PaymentTransaction.objects.filter(
                order=order, kind__in=RECEIPT_KINDS
            )
            .annotate(already_returned=taken_out("refunds__"))
            .order_by("created_at", "id")
        )
        # Not a second join on the same query: two multi-valued relations
        # would multiply each other's rows.
        reserved = dict(
            RefundAttempt.objects.live()
            .filter(order=order, kind=RefundAttemptKind.PROVIDER)
            .values_list("charge")
            .annotate(held=Sum("amount", output_field=AMOUNT))
        )
        balances = []
        for charge in charges:
            left = (
                charge.amount.amount
                - charge.already_returned
                - reserved.get(charge.pk, ZERO)
            )
            if left > 0:
                balances.append(ChargeBalance(charge, left))
        return balances

    @classmethod
    def refundable(cls, order: Order) -> Decimal:
        """What can still be refunded for *order*: received minus refunded,
        payment by payment (a refund is made against one payment)."""
        return sum((b.refundable for b in cls.balances(order)), ZERO)

    @classmethod
    def refundable_value(cls, order: Order) -> Decimal:
        """The value that can still be refunded for *order*: the
        provider's money (:meth:`refundable`) first, then what the order
        paid with gift cards and points."""
        return cls.refundable(order) + StoredValues.stored_value_refundable(
            order
        )

    @classmethod
    def outstanding(cls, order: Order) -> Decimal:
        """What paid for *order* has not gone back yet: what can still be
        refunded, plus what refunds still PENDING hold."""
        return cls.refundable_value(order) + rows_total(
            RefundAttempt.objects.live().filter(order=order)
        )

    @classmethod
    def refund_open(cls, order: Order) -> bool:
        """Whether money paid for *order* can still be refunded.

        Either the ledger holds refundable money, or the order was paid
        through a registered provider whose capture the ledger never
        recorded: ``RefundService.refund_order`` reads that from the provider
        once (:meth:`ensure_charge`), so the money is refundable although
        :meth:`refundable` is 0. A cheap predicate on purpose (no provider
        call): it decides whether an admin button is drawn and whether an
        order may be closed as REFUNDED. An order paid without a provider
        (cash, gift cards, points) is not open: nothing can be refunded
        through one.

        A refund still PENDING keeps it open too, whatever its kind, even
        when it holds everything that was left: its money has not gone back,
        and the order's refund dialog is where it is finished (a gift card
        and points share by repeating its amount, a lines refund by its
        retry) or pointed to Record refund outcome.
        """

        if cls.refundable_value(order) > 0:
            return True
        if RefundAttempt.objects.live().filter(order=order).exists():
            return True
        pay_way = order.pay_way
        return bool(
            order.payment_id
            and pay_way is not None
            and pay_way.provider_code
            in payment_module.registered_provider_codes()
            and order.payment_status in _HELD_PAYMENT_STATUSES
            and not cls.captured(order)
        )

    @classmethod
    def refund_status(cls, order: Order) -> PaymentStatus:
        """The payment status of an order that has had a refund.

        REFUNDED means nothing is left to return: refunds and chargebacks
        cover what a provider or a courier received, AND what the order paid
        with gift cards and points has gone back (:meth:`stored_value`). It
        is the state that releases what hangs off the order's total (the
        loyalty points it earned are reversed once, with the last refund).
        Below that the order is PARTIALLY_REFUNDED, and an order whose every
        refund was reversed (the provider reported them failed) and nothing
        else returned is back to COMPLETED. Derived from the ledgers' sums
        and nothing else, so it cannot go backwards the way a status
        written by each path could.

        An order whose money was never collected keeps the status it has:
        giving back the gift card or the points it was partly paid with
        settles nothing of the cash it still owes, or of the cash nobody
        will collect any more. REFUNDED there would stop the courier's
        payout from being recorded, or hide that the order closed unpaid.
        The status is read fresh, under the order lock the callers hold.
        """
        captured = cls.captured(order)
        if captured <= 0 and order.amount_due.amount > 0:
            current = Order.objects.values_list(
                "payment_status", flat=True
            ).get(pk=order.pk)
            if current not in CHARGED_PAYMENT_STATUSES:
                return PaymentStatus(current)
        refunded = cls.refunded(order)
        stored = StoredValues.stored_value(order)
        if refunded <= 0 and stored.returned <= 0:
            return PaymentStatus.COMPLETED
        if refunded + cls.charged_back(order) >= captured and stored.left <= 0:
            return PaymentStatus.REFUNDED
        return PaymentStatus.PARTIALLY_REFUNDED

    @classmethod
    def plan_refund(
        cls, order: Order, amount: Money | None
    ) -> list[tuple[PaymentTransaction, Money]]:
        """Which payments a refund of *amount* is made against, and how much
        of each; ``None`` plans everything that can be refunded.

        A refund goes against one payment, so an amount larger than any
        single payment's remainder is split across payments, oldest first.
        A share against cash a courier collected (:func:`is_cash_collection`)
        has no provider to refund it: the merchant pays it back and says
        how (``RefundBooking.book_cod_refund``). The caller has already refused an
        amount above :meth:`refundable`.
        """
        plan: list[tuple[PaymentTransaction, Money]] = []
        left = None if amount is None else amount.amount
        for charge, remainder in cls.balances(order):
            share = remainder if left is None else min(remainder, left)
            plan.append((charge, Money(share, charge.amount.currency)))
            if left is not None:
                left -= share
                if left <= 0:
                    break
        return plan

    @staticmethod
    def left_on(charge: PaymentTransaction) -> Decimal:
        """What is still in this one payment: captured minus what refunds
        and chargebacks took out of it."""
        return (
            charge.amount.amount
            - charge.refunds.aggregate(total=taken_out())["total"]
        )
