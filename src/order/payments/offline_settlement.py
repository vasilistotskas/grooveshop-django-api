"""Offline settlement: money that is settled off the platform.

``OfflineSettlementService`` records the cash a courier collected on delivery
and the money a staff member confirmed: a bank transfer, or the cash of a
courier company we do not talk to.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import Enum

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _
from django_stubs_ext import StrOrPromise
from djmoney.money import Money

from order.closed_unpaid import had_closed_unpaid
from order.couriers import parcel_number
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import (
    CHARGED_PAYMENT_STATUSES,
    RECEIVED_STATUSES,
    SETTLED_PAYMENT_STATUSES,
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import PaymentError
from order.lifecycle.service import OrderLifecycleService
from order.models.history import OrderHistory
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.ledger_entries import LedgerEntries
from order.payments.ledger_sums import RECEIPT_KINDS
from order.payments.payment_ledger import (
    OFFLINE_TRANSFER_PROVIDER,
    OTHER_COURIER_PROVIDER,
)
from order.signals import order_paid
from pay_way.enum.settlement import PaySettlement
from shipping.followed_parcel import cash_to_come
from shipping.interfaces import CollectedCash


class CashSettlement(Enum):
    """What a courier's proof that it collected cash did to the order
    (:meth:`OfflineSettlementService.settle_cod_payment`)."""

    #: The order was waiting for this money, and is paid.
    PAID = "paid"
    #: The order had closed unpaid: the money is on its ledger, owed back.
    AFTER_CLOSE = "after_close"
    #: Its ledger has another payment, held or gone back since: booked beside
    #: it. What the order then holds above what it is for is an overcharge.
    SECOND = "second"
    #: Nothing new: this collection is booked, or the order was paid and its
    #: ledger has no payment.
    KNOWN = "known"
    #: The ledger holds this collection for another order: refused, nothing
    #: is written.
    ANOTHER_ORDERS = "another_orders"


class OfflineSettlementService:
    @staticmethod
    def why_not_confirmed(order: Order) -> StrOrPromise | None:
        """Why staff do not confirm the payment of *order* by hand now, or
        ``None`` when they do.

        Two kinds of money arrive with no provider or courier to report it: a
        bank transfer, and the cash of an order paid on delivery that another
        courier company delivered. The second only once the customer has the
        goods (staff may have completed the order meanwhile), and never while
        it follows a parcel whose own courier reports the cash
        (``shipping.followed_parcel.cash_to_come``).
        """
        pay_way = order.pay_way
        settlement = None if pay_way is None else pay_way.settlement
        on_delivery = settlement in PaySettlement.collected_on_delivery()
        if not on_delivery and settlement != PaySettlement.OFFLINE_TRANSFER:
            return _(
                "Only a bank transfer or a payment on delivery can be "
                "confirmed by hand. Online payments are recorded by the "
                "payment provider."
            )
        if on_delivery and order.payment_status == PaymentStatus.REFUNDED:
            return _(
                "The payment of this order went back to the customer, so "
                "nothing is due for it. If a courier company that does not "
                "report to the platform collected cash for it since, that cash "
                "is not recorded here. Give it back to them, or, if they kept "
                "the goods, issue a receipt for it yourself."
            )
        if on_delivery and order.payment_status in CHARGED_PAYMENT_STATUSES:
            return _(
                "The payment of this order is already recorded. If a second "
                "courier company collected cash for it too, the customer paid "
                "twice: give that amount back to them."
            )
        if order.payment_status in SETTLED_PAYMENT_STATUSES:
            return _("This order is not waiting for a payment.")
        if on_delivery and order.status not in RECEIVED_STATUSES:
            return _(
                "The payment on delivery is confirmed once the order is "
                "delivered."
            )
        if cash_to_come(order).of_its_parcel:
            if not on_delivery:
                return _(
                    "The courier of this order's parcel collects cash for it "
                    "and reports that itself. If the customer paid by "
                    "transfer, cancel the voucher before the parcel leaves. "
                    "Once ACS has delivered it, press “Record COD received "
                    "outside ACS” on the shipment."
                )
            return _(
                "The courier of this order's parcel reports the cash itself. "
                "The order is marked as paid when it does."
            )
        return None

    @classmethod
    @transaction.atomic
    def confirm_offline_payment(
        cls,
        order: Order,
        *,
        amount: Money,
        reference: str,
        courier: str,
        confirmed_by: str,
        note: str = "",
    ) -> None:
        """Record, on a staff member's word, that the money of an order
        arrived where no provider and no courier of ours reports it.

        An order's ``payment_status`` is never typed in (the admin form
        shows it read-only, since a form save once marked orders paid with
        no charge behind them), so this is the one door for such money. It is
        narrow on purpose: only for an order :meth:`why_not_confirmed` lets
        through, only for exactly what the order costs (a short or over
        payment is for the staff member to resolve first), and only with a
        reference. Online providers never come through here: their payments
        are recorded by the provider's own confirmed event.

        What it does depends on how the order is paid:

        * A bank transfer (*courier* is empty). *reference* is the bank's id
          and the ledger's key, so one transfer cannot pay two orders. A
          PENDING order moves to PROCESSING like any paid order, which fires
          ``order_paid``.
        * Cash that *courier*, a company we do not talk to, collected on
          delivery. *reference* is of its payout, which can cover many orders,
          so the key is the order. The rest is as after ACS's payout
          (:meth:`settle_cod_payment`, :meth:`follow_collection`).

        Written together, under the order's lock: the ledger row, the payment
        status and the history entry saying who confirmed what and when. A
        courier's own report and a voucher being issued take the same lock
        first (``shipping.locks``), so neither comes between the question and
        the write.
        """

        locked = Order.objects.select_for_update().get(pk=order.pk)
        if (why := cls.why_not_confirmed(locked)) is not None:
            raise PaymentError(why)
        on_delivery = locked.pay_way.is_collected_on_delivery
        reference, courier = reference.strip(), courier.strip()
        if not reference:
            raise PaymentError(
                _("Give the reference of the courier company's payout.")
                if on_delivery
                else _(
                    "Give the bank's transaction reference for the transfer."
                )
            )
        if on_delivery and not courier:
            raise PaymentError(
                _("Give the courier company that collected the cash.")
            )
        if amount.amount != locked.amount_due.amount:
            raise PaymentError(
                _("The order costs {due}; confirm exactly that amount.").format(
                    due=locked.amount_due
                )
            )
        previous = locked.payment_status
        if on_delivery:
            provider = OTHER_COURIER_PROVIDER
            parcel = parcel_number(locked)
            of_the_courier = {"courier": courier, "parcel": parcel}
            cls._book_another_couriers_cash(
                locked,
                amount=amount,
                parcel=parcel,
                description=(
                    f"Confirmed by {confirmed_by}: "
                    f"{courier}, payout {reference}. {note}"
                ),
            )
        else:
            provider = OFFLINE_TRANSFER_PROVIDER
            of_the_courier = {}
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
            LedgerEntries.mark_paid(locked, payment_method=provider)
        OrderHistory.log_payment_update(
            order=locked,
            previous_value={"payment_status": previous},
            new_value={
                "payment_status": PaymentStatus.COMPLETED,
                "provider": provider,
                "reference": reference,
                "amount": str(amount.amount),
                "confirmed_by": confirmed_by,
                "note": note,
                **of_the_courier,
            },
        )
        if on_delivery:
            # Silent, as after a courier's own proof: the customer paid in
            # person and heard of the delivery then.
            cls.follow_collection(locked, silent_for_customer=True)
        elif locked.status == OrderStatus.PENDING:
            OrderLifecycleService.update_order_status(
                locked, OrderStatus.PROCESSING
            )
        order.refresh_from_db(
            fields=["status", "payment_status", "payment_method"]
        )

    @classmethod
    def _book_another_couriers_cash(
        cls, order: Order, *, amount: Money, parcel: str, description: str
    ) -> None:
        """Book *amount* on *order*, locked by the caller.

        The key names the order, and then its *parcel*: staff say of each order
        that its cash came, so no other order's cash stands in its way, though
        it has the same number (two orders in one parcel, two companies, a
        number corrected since). Once per order is what its payment status
        holds.
        """
        key = f"order-{order.pk}/{parcel}" if parcel else f"order-{order.pk}"
        cls.settle_cod_payment(
            order,
            amount=amount,
            provider=OTHER_COURIER_PROVIDER,
            reference=key[:255],
            description=description,
        )

    @staticmethod
    def cash_under_its_number(order: Order) -> list[tuple[int, str]]:
        """The other orders for which staff recorded cash under the number
        *order* follows, each with the company that collected it: it may be
        their parcel too, another company's, or one of the numbers is wrong.
        For staff to read, never a refusal."""
        parcel = parcel_number(order)
        if not parcel:
            return []
        return list(
            OrderHistory.objects.payment_changes()
            .filter(
                # The few orders the ledger names, before their history is read.
                order__in=PaymentTransaction.objects.filter(
                    provider=OTHER_COURIER_PROVIDER
                ).values("order"),
                new_value__provider=OTHER_COURIER_PROVIDER,
                new_value__parcel=parcel,
            )
            .exclude(order=order)
            .order_by("order")
            .values_list("order", "new_value__courier")
        )

    @staticmethod
    def follow_collection(order: Order, *, silent_for_customer: bool) -> None:
        """What follows cash that paid *order*, whoever says it was collected:
        ``order_paid``, and the step to COMPLETED of one that is delivered
        (its points and its referral reward with it). One that staff completed
        before the cash came had all of that then: completing an order never
        asks for its payment, so ``order_completed`` is not sent again."""
        # Every Purchase event reuses the id stored at checkout, so sending this
        # twice sends one event.
        order_paid.send(sender=Order, order=order)
        OrderLifecycleService.maybe_advance_to_completed(
            order, silent_for_customer=silent_for_customer
        )

    @classmethod
    @transaction.atomic
    def settle_cod_payment(
        cls,
        order: Order,
        *,
        amount: Money,
        provider: str,
        reference: str,
        description: str = "",
    ) -> CashSettlement:
        """Mark a cash-on-delivery order paid and record the collection.

        What a courier's COD evidence (ACS payout row, ACS "received
        outside" action, BoxNow ``delivered`` event), or a staff member's word
        for another courier (*description* says whose), does to an order, in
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
        what a refund acts on. One whose ledger has another payment gets the
        second row, which raises the overcharge alert, and its payment status
        stays: what a refund of that payment returned is credited and out of the
        turnover, and money that comes later does not sell it again by itself.
        Staff say that it did (``order.lifecycle.kept_goods``).
        :meth:`cash_settlements` decides which it is.

        A collection the ledger holds for another order is refused: one
        parcel's cash pays one order.
        """
        locked = (
            Order.objects.select_for_update()
            .only("payment_status", "closed_unpaid_at", "sale_restored_at")
            .get(pk=order.pk)
        )
        [settlement] = cls.cash_settlements(
            locked, [CollectedCash(amount, provider, reference)]
        )
        if settlement is CashSettlement.KNOWN:
            return settlement
        # The insert has the last word: another order can take the reference
        # after it was looked up.
        if not LedgerEntries.record_cod_collection(
            order,
            amount=amount,
            provider=provider,
            reference=reference,
            description=description,
        ):
            return CashSettlement.ANOTHER_ORDERS
        if settlement is CashSettlement.PAID:
            LedgerEntries.mark_paid(order, payment_method=provider)
        return settlement

    @staticmethod
    def cash_settlements(
        order: Order, collected: Sequence[CollectedCash]
    ) -> list[CashSettlement]:
        """What :meth:`settle_cod_payment` does to *order* with each of
        *collected*, booked one after the other; nothing is written.

        An order waits for money until its payment is settled: one whose card
        was declined before it was sent for cash does too, and so does one that
        only a payment of another amount came for, given back or not
        (``PaymentLedger.was_paid``). One that is paid
        with no payment on its ledger (staff recorded it by hand, or the
        provider's capture never reached it) is left as it is: this may be the
        very money that paid it. A payment that is there is other money, a
        bank transfer too: none is confirmed while the courier's cash is still
        to come (:meth:`why_not_confirmed`). :meth:`is_unbooked_q` is this rule
        for a list.
        """
        waiting = order.payment_status not in SETTLED_PAYMENT_STATUSES
        has_payment = PaymentTransaction.objects.filter(
            order=order, kind__in=RECEIPT_KINDS
        ).exists()
        settlements = []
        for cash in collected:
            is_money = cash.amount.amount > 0
            owner = OfflineSettlementService.collection_owner(cash)
            if is_money and owner not in (None, order.pk):
                settlement = CashSettlement.ANOTHER_ORDERS
            elif waiting:
                settlement = CashSettlement.PAID
                waiting = False
                has_payment = has_payment or is_money
            elif not is_money or owner is not None:
                settlement = CashSettlement.KNOWN
            elif had_closed_unpaid(order):
                settlement = CashSettlement.AFTER_CLOSE
            elif has_payment:
                settlement = CashSettlement.SECOND
            else:
                settlement = CashSettlement.KNOWN
            settlements.append(settlement)
        return settlements

    @staticmethod
    def collection_owner(cash: CollectedCash) -> int | None:
        """The order whose ledger holds the collection *cash* names."""
        return (
            PaymentTransaction.objects.filter(
                kind=PaymentTransactionKind.COD_COLLECTION,
                provider=cash.provider,
                provider_reference=cash.reference,
            )
            .values_list("order_id", flat=True)
            .first()
        )

    @staticmethod
    def is_unbooked_q(provider: str, number_field: str) -> Q:
        """Shipments whose cash, which *provider* collected under the number in
        their *number_field*, :meth:`settle_cod_payment` would book, as a ``Q``
        on a carrier's shipment."""
        payments = PaymentTransaction.objects.filter(
            order=OuterRef("order"), kind__in=RECEIPT_KINDS
        )
        return ~Q(
            Exists(
                payments.filter(
                    kind=PaymentTransactionKind.COD_COLLECTION,
                    provider=provider,
                    provider_reference=OuterRef(number_field),
                )
            )
        ) & (
            ~Q(order__payment_status__in=SETTLED_PAYMENT_STATUSES)
            | Q(order__closed_unpaid_at__isnull=False)
            | Q(Exists(payments))
        )
