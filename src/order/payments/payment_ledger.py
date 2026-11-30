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

Every ``record_*`` method must run with the order row locked by the
caller (``select_for_update``): the sums read here and the row written
here have to be one step. Rows are keyed on the provider's own id for the
movement (``unique_payment_transaction_reference``), so a delivery
repeated by the provider records nothing the second time and says so by
returning ``created=False``.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NamedTuple

from django.db import transaction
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
from django.utils import timezone
from djmoney.money import Money

from order.enum.payment_transaction import (
    PaymentFeeSource,
    PaymentTransactionKind,
)
from order.enum.status import PaymentStatus
from order.exceptions import (
    CurrencyMismatchError,
    PaymentStatusUnavailableError,
)
from order.models.credit_allocation import CreditAllocation
from order.models.payment_transaction import PaymentTransaction
from order.models.pending_payment_fee import PendingPaymentFee
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
    RefundAttemptStatus,
)
from order.signals import order_charged_back

if TYPE_CHECKING:
    from order.models.order import Order

logger = logging.getLogger(__name__)

_ZERO = Decimal(0)

#: What a provider may differ from the order's total by (rounding on its
#: side) before a confirmed charge is treated as not matching the order, and
#: before the money held for an order is more than it is for.
PAYMENT_AMOUNT_TOLERANCE = Decimal("0.01")
_AMOUNT = DecimalField(max_digits=11, decimal_places=2)

#: The rows that put money into the ledger and can be paid back out of it.
_RECEIPT_KINDS = (
    PaymentTransactionKind.CHARGE,
    PaymentTransactionKind.COD_COLLECTION,
    PaymentTransactionKind.OFFLINE_COLLECTION,
)

#: The provider code of money a staff member confirmed arrived by bank
#: transfer (``PaymentSettlementService.confirm_offline_payment``). Not a registered
#: payment provider, so nothing can mistake it for one.
OFFLINE_TRANSFER_PROVIDER = "bank_transfer"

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


class StoredValue(NamedTuple):
    """What an order paid with gift cards and loyalty points, and how much
    of it has gone back. All in the order's currency.

    Read from the gift-card and points ledgers, never from a counter, so a
    credit made by a cancel and one made by a refund add up. ``gift_card_*``
    is what the cards gave for the order (REDEEM) and what came back
    (REFUND_CREDIT); ``points_*`` the points spent on it and the points
    restored, with ``points_value`` the order's loyalty discount that the
    spent points were worth.
    """

    gift_card_total: Decimal
    gift_card_returned: Decimal
    points_spent: int
    points_restored: int
    points_value: Decimal

    @property
    def gift_card_left(self) -> Decimal:
        return max(self.gift_card_total - self.gift_card_returned, _ZERO)

    @property
    def points_left(self) -> int:
        return max(self.points_spent - self.points_restored, 0)

    @property
    def points_value_left(self) -> Decimal:
        if not self.points_spent:
            return _ZERO
        return (
            self.points_value * self.points_left / self.points_spent
        ).quantize(Decimal("0.01"))

    @property
    def left(self) -> Decimal:
        """The value that has not gone back."""
        return self.gift_card_left + self.points_value_left

    @property
    def returned(self) -> Decimal:
        """The value that has."""
        return self.gift_card_returned + (
            self.points_value - self.points_value_left
            if self.points_spent
            else _ZERO
        )


class ChargebackOutcome(NamedTuple):
    """What :meth:`PaymentLedger.record_chargeback` did: the row (``None``
    when nothing was left to take), whether it is new, the amount the
    provider named, the amount recorded (capped at what the payment held)
    and what refunds and chargebacks had already taken from the payment."""

    row: PaymentTransaction | None
    created: bool
    requested: Money
    recorded: Money
    returned: Decimal


def is_cash_collection(row: PaymentTransaction) -> bool:
    """Money no payment provider moved (cash a courier collected, a bank
    transfer a staff member confirmed): there is no provider to refund it
    through, so the merchant pays it back themselves."""
    return row.kind in (
        PaymentTransactionKind.COD_COLLECTION,
        PaymentTransactionKind.OFFLINE_COLLECTION,
    )


def _total(rows: QuerySet[PaymentTransaction]) -> Decimal:
    return rows.aggregate(
        total=Coalesce(Sum("amount", output_field=_AMOUNT), _ZERO)
    )["total"]


def _taken_out(prefix: str = ""):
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
                output_field=_AMOUNT,
            )
        ),
        _ZERO,
    )


class PaymentLedger:
    @staticmethod
    def captured(order: Order) -> Decimal:
        """What was received for *order*: what providers captured and what
        couriers collected in cash."""
        return _total(
            PaymentTransaction.objects.filter(
                order=order, kind__in=_RECEIPT_KINDS
            )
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
        return rows.aggregate(total=_taken_out())["total"]

    @staticmethod
    def charged_back(order: Order) -> Decimal:
        """What card networks took back out of *order*'s payments after a
        lost dispute."""
        return _total(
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
        return _total(rows)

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
        ).aggregate(total=_taken_out())["total"]

    @classmethod
    def balances(cls, order: Order) -> list[ChargeBalance]:
        """Every payment of *order* with money left in it, oldest first: a
        provider's CHARGE or a courier's COD_COLLECTION. Money a chargeback
        took back, and money a PENDING refund attempt holds, is not left in
        it."""
        charges = (
            PaymentTransaction.objects.filter(
                order=order, kind__in=_RECEIPT_KINDS
            )
            .annotate(already_returned=_taken_out("refunds__"))
            .order_by("created_at", "id")
        )
        # Not a second join on the same query: two multi-valued relations
        # would multiply each other's rows.
        reserved = dict(
            RefundAttempt.objects.live()
            .filter(order=order, kind=RefundAttemptKind.PROVIDER)
            .values_list("charge")
            .annotate(held=Sum("amount", output_field=_AMOUNT))
        )
        balances = []
        for charge in charges:
            left = (
                charge.amount.amount
                - charge.already_returned
                - reserved.get(charge.pk, _ZERO)
            )
            if left > 0:
                balances.append(ChargeBalance(charge, left))
        return balances

    @classmethod
    def refundable(cls, order: Order) -> Decimal:
        """What can still be refunded for *order*: received minus refunded,
        payment by payment (a refund is made against one payment)."""
        return sum((b.refundable for b in cls.balances(order)), _ZERO)

    @staticmethod
    def stored_value(
        order: Order, *, before: datetime | None = None
    ) -> StoredValue:
        """What *order* paid with gift cards and points, and what has gone
        back (:class:`StoredValue`). With *before*, what had gone back by
        that moment."""
        from giftcard.enum import GiftCardTransactionKind
        from giftcard.models import GiftCardTransaction
        from loyalty.enum import TransactionType
        from loyalty.models.transaction import PointsTransaction

        cut = {} if before is None else {"created_at__lt": before}

        def gift_card(kind) -> Decimal:
            return GiftCardTransaction.objects.filter(
                order=order, kind=kind, **cut
            ).aggregate(total=Coalesce(Sum("amount"), _ZERO))["total"]

        def points(**filters) -> int:
            return PointsTransaction.objects.filter(
                reference_order=order, **filters, **cut
            ).aggregate(total=Coalesce(Sum("points"), 0))["total"]

        # An order that paid with neither has nothing to read: the common
        # case costs no query.
        has_gift_card = bool(order.gift_card_amount.amount)
        has_points = bool(order.loyalty_discount.amount)
        return StoredValue(
            gift_card_total=(
                -gift_card(GiftCardTransactionKind.REDEEM)
                if has_gift_card
                else _ZERO
            ),
            gift_card_returned=(
                gift_card(GiftCardTransactionKind.REFUND_CREDIT)
                if has_gift_card
                else _ZERO
            ),
            points_spent=(
                -points(transaction_type=TransactionType.REDEEM)
                if has_points
                else 0
            ),
            points_restored=(
                points(transaction_type=TransactionType.ADJUST, points__gt=0)
                if has_points
                else 0
            ),
            points_value=order.loyalty_discount.amount,
        )

    @staticmethod
    def split_stored_value(
        stored: StoredValue, amount: Decimal
    ) -> tuple[Decimal, int]:
        """How *amount* of value going back onto gift cards and points
        divides: ``(gift card amount, points)``.

        In proportion to what each has not yet got back, so both are used
        up together and the last refund returns exactly what is left (no
        cent or point is lost to rounding). The one rule, read when a refund
        is claimed (the gift-card part is what owes a credit document) and
        again when it is executed."""
        left = stored.left
        amount = min(amount, left)
        if amount >= left:
            return stored.gift_card_left, stored.points_left
        gift_card = (amount * stored.gift_card_left / left).quantize(
            Decimal("0.01"), rounding="ROUND_DOWN"
        )
        points = (
            int(
                stored.points_left
                * (amount - gift_card)
                / stored.points_value_left
            )
            if stored.points_value_left
            else 0
        )
        return gift_card, points

    @staticmethod
    def stored_gift_card_returned_by(attempt: RefundAttempt) -> Decimal:
        """What *attempt* put back onto gift cards: the part of a stored
        value refund that is payment the receipt holds (points are a
        discount)."""
        from giftcard.models import GiftCardTransaction

        return GiftCardTransaction.objects.filter(
            refund_attempt=attempt
        ).aggregate(total=Coalesce(Sum("amount"), _ZERO))["total"]

    @staticmethod
    def stored_returned_by(order: Order, attempt: RefundAttempt) -> Money:
        """What *attempt* actually put back onto gift cards and points, read
        from the rows that name it. Not the amount it claimed: a cancel or a
        racing refund may have returned part of it first, and the ledgers
        only credit what is still owed."""
        from loyalty.models.transaction import PointsTransaction

        gift_card = PaymentLedger.stored_gift_card_returned_by(attempt)
        points = PointsTransaction.objects.filter(
            refund_attempt=attempt
        ).aggregate(total=Coalesce(Sum("points"), 0))["total"]
        stored = PaymentLedger.stored_value(order)
        points_value = (
            (stored.points_value * points / stored.points_spent).quantize(
                Decimal("0.01")
            )
            if points and stored.points_spent
            else _ZERO
        )
        return Money(gift_card + points_value, attempt.amount.currency)

    @staticmethod
    def stored_returned_at(attempt: RefundAttempt) -> datetime | None:
        """When *attempt* put value back: the first row that names it (the
        same clock ``stored_value(before=...)`` cuts by)."""
        from giftcard.models import GiftCardTransaction
        from loyalty.models.transaction import PointsTransaction

        moments = [
            qs.order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
            for qs in (
                GiftCardTransaction.objects.filter(refund_attempt=attempt),
                PointsTransaction.objects.filter(refund_attempt=attempt),
            )
        ]
        moments = [m for m in moments if m is not None]
        return min(moments) if moments else None

    @classmethod
    def stored_value_refundable(cls, order: Order) -> Decimal:
        """What can still go back onto gift cards and points: what has not
        gone back, less what PENDING stored-value attempts hold."""
        held = _total(
            RefundAttempt.objects.live().filter(
                order=order, kind=RefundAttemptKind.STORED_VALUE
            )
        )
        return max(cls.stored_value(order).left - held, _ZERO)

    @classmethod
    def refundable_value(cls, order: Order) -> Decimal:
        """The value that can still be refunded for *order*: the
        provider's money (:meth:`refundable`) first, then what the order
        paid with gift cards and points."""
        return cls.refundable(order) + cls.stored_value_refundable(order)

    @classmethod
    def outstanding(cls, order: Order) -> Decimal:
        """What paid for *order* has not gone back yet: what can still be
        refunded, plus what refunds still PENDING hold."""
        return cls.refundable_value(order) + _total(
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
        from order.payments.payment import registered_provider_codes

        if cls.refundable_value(order) > 0:
            return True
        if RefundAttempt.objects.live().filter(order=order).exists():
            return True
        pay_way = order.pay_way
        return bool(
            order.payment_id
            and pay_way is not None
            and pay_way.provider_code in registered_provider_codes()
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
        """
        refunded = cls.refunded(order)
        stored = cls.stored_value(order)
        if refunded <= 0 and stored.returned <= 0:
            return PaymentStatus.COMPLETED
        if (
            refunded + cls.charged_back(order) >= cls.captured(order)
            and stored.left <= 0
        ):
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
        how (``RefundService.book_cod_refund``). The caller has already refused an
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
    def _record(
        order: Order,
        *,
        kind: PaymentTransactionKind,
        amount: Money,
        provider: str,
        reference: str,
        sync: bool = True,
        **extra,
    ) -> tuple[PaymentTransaction, bool]:
        """Write one ledger row. *sync* is off for a row whose effect on the
        overcharge flag is only known once its credit allocation is decided
        (a refund, a reversal): the caller syncs afterwards."""
        # One currency per order: every sum below adds amounts without
        # converting, so a row in another currency would be counted as if it
        # were the order's.
        if amount.currency != order.amount_due.currency:
            raise CurrencyMismatchError(
                paid=amount.currency, expected=order.amount_due.currency
            )
        row, created = PaymentTransaction.objects.get_or_create(
            provider=provider,
            provider_reference=reference,
            kind=kind,
            defaults={"order": order, "amount": amount, **extra},
        )
        if row.order_id != order.pk:
            logger.error(
                "Payment %s %s %r is already recorded for order %s, not "
                "order %s",
                provider,
                kind,
                reference,
                row.order_id,
                order.pk,
            )
        if created:
            PaymentLedger._apply_pending_fee(row)
            if sync:
                PaymentLedger.sync_overcharge(order, row)
        return row, created

    @classmethod
    def held(
        cls, order: Order, *, before: PaymentTransaction | None = None
    ) -> Decimal:
        """What the ledger holds for *order* now: received, less what was
        paid back by refunds. A lost dispute is not taken off here: what it
        took is sale money lost unless it hit the duplicate payment itself
        (:meth:`excess_held`). With *before*, as it stood just before that
        ledger row (rows are ordered by creation, ties by id)."""
        rows = PaymentTransaction.objects.filter(order=order)
        if before is not None:
            rows = rows.filter(
                Q(created_at__lt=before.created_at)
                | Q(created_at=before.created_at, pk__lt=before.pk)
            )
        return (
            _total(rows.filter(kind__in=_RECEIPT_KINDS))
            - rows.filter(
                kind__in=(
                    PaymentTransactionKind.REFUND,
                    PaymentTransactionKind.REFUND_REVERSAL,
                )
            ).aggregate(total=_taken_out())["total"]
        )

    @classmethod
    def sync_overcharge(cls, order: Order, trigger: PaymentTransaction) -> None:
        """Keep ``Order.overcharged_at`` equal to the ledger: set while
        :meth:`held` exceeds what the order is STILL for by more than the
        rounding tolerance (:meth:`overcharge_held`), cleared when refunds or a
        chargeback bring it back.
        What the order is for is ``calculate_order_total_amount()``, the one
        figure every payment path charges and compares a capture with (lines
        and extras, less promotion, loyalty and gift card), less the goods
        already returned. It is not
        ``amount_due``: that column is a copy written at creation, and an
        order from the previous release can carry its default 0. The
        figure cannot move after placement: the admin and the API have no
        way to edit the lines or the amounts that feed it.

        Called from :meth:`_record` for every new row, under the caller's
        order lock, so the sums and the stamp are one step. The ops email
        goes out once, on the change from clear to set: a row the provider
        redelivers is not new and never reaches here, and a figure that is
        still over after another row changes nothing. Nothing is refunded
        here: which payment to give back is a person's call. *trigger* is
        the row that made the change, named in the alert.
        """
        excess = cls.overcharge_held(order)
        over = excess > 0
        if over == (order.overcharged_at is not None):
            return
        order.overcharged_at = timezone.now() if over else None
        order.save(update_fields=["overcharged_at"])
        if over:
            cls._alert_overcharge(
                order, trigger, Money(excess, order.amount_due.currency)
            )

    @classmethod
    def excess_held(
        cls, order: Order, *, before: PaymentTransaction | None = None
    ) -> Decimal:
        """What the ledger holds above what the order is STILL for, zero
        while within the rounding tolerance: the duplicate-payment excess a
        refund pays back first (:meth:`refundable_excess` reads it). What the
        order is still for is its total less the goods already returned: a
        refund of goods lowers what the ledger holds without making what is
        left a duplicate. A chargeback is in neither term: what a lost
        dispute took is sale money lost, never a credit and never what a
        duplicate payment is measured against, so the excess is the same
        whether the dispute is undecided, kept or returned and never depends
        on when staff decide. The one limit is money: the excess is at most
        what the provider still holds (captures less refunds and less every
        dispute). With *before*, the figure as it stood just
        before that ledger row, every input read at that one cut
        (:meth:`held`, and :meth:`goods_returned`, which ignores
        reversals booked at or after it)."""
        held = cls.held(order, before=before)
        excess = (
            held
            - order.calculate_order_total_amount().amount
            + cls.goods_returned(order, before=before)
        )
        # A money fact, not a rule: no refund can pay back more than the
        # provider still holds (what lost disputes took is gone).
        excess = min(excess, held - cls._charged_back_before(order, before))
        return excess if excess > PAYMENT_AMOUNT_TOLERANCE else _ZERO

    @staticmethod
    def goods_returned(
        order: Order, *, before: PaymentTransaction | None = None
    ) -> Decimal:
        """The goods the provider's money has paid back, as it stood at a cut:
        what every refund that moved before the ledger row *before* (``None``:
        every one that moved) returned of goods (``goods_claimed``: what it
        owed after the duplicate payment), less what the provider reported
        failed of it by the same cut. A reversal booked at or after the cut is
        not yet known there, however late the refund is decided. Gift card and
        points returns are not the provider's money; a chargeback is no part of
        it (:meth:`excess_held` takes off only what a lost dispute
        took of the duplicate payment itself: a dispute on the sale is sale
        money lost, whichever way staff decide its goods). A refund's
        duplicate-payment part owes no credit and is no goods: the order is
        still for what the ledger holds less this, so the excess is what is
        above it (:meth:`excess_held`)."""
        rows = (
            CreditAllocation.objects.filter(
                order=order,
                moved_at__isnull=False,
                goods_claimed__gt=0,
                decision__isnull=True,
            )
            .exclude(refund_attempt__kind=RefundAttemptKind.STORED_VALUE)
            .select_related("refund", "refund_attempt__refund")
        )
        if before is not None:
            rows = rows.filter(moved_at__lt=before.created_at)
        sources = [
            (row, row.refund or row.refund_attempt.refund) for row in rows
        ]
        if not sources:
            return _ZERO
        reversals = PaymentTransaction.objects.filter(
            kind=PaymentTransactionKind.REFUND_REVERSAL,
            provider_reference__in={
                refund.provider_reference for _row, refund in sources if refund
            },
        )
        if before is not None:
            reversals = reversals.filter(
                Q(created_at__lt=before.created_at)
                | Q(created_at=before.created_at, pk__lt=before.pk)
            )
        failed: dict[tuple[str, str], Decimal] = {}
        for reversal in reversals:
            key = (reversal.provider, reversal.provider_reference)
            failed[key] = failed.get(key, _ZERO) + Decimal(
                reversal.amount.amount
            )
        total = _ZERO
        for row, refund in sources:
            paid = Decimal((refund or row.refund_attempt).amount.amount)
            if refund:
                paid -= failed.get(
                    (refund.provider, refund.provider_reference), _ZERO
                )
            total += max(min(row.goods_claimed, paid), _ZERO)
        return total

    @staticmethod
    def _charged_back_before(
        order: Order, before: PaymentTransaction | None
    ) -> Decimal:
        """What lost disputes had taken from *order*'s payments by the ledger
        row *before* (``None``: all of it)."""
        rows = PaymentTransaction.objects.filter(
            order=order, kind=PaymentTransactionKind.CHARGEBACK
        )
        if before is not None:
            rows = rows.filter(
                Q(created_at__lt=before.created_at)
                | Q(created_at=before.created_at, pk__lt=before.pk)
            )
        return _total(rows)

    @classmethod
    def overcharge_held(cls, order: Order) -> Decimal:
        """What the customer paid above what the order is for, in money: the
        operational figure behind ``Order.overcharged_at`` ("refund this").
        Unlike :meth:`excess_held`, which says what a refund owes no credit
        for, it counts what lost disputes took back (the card network
        already returned that money) and the goods of a chargeback staff
        decided came back (it lowers what the order is for)."""
        excess = (
            cls.held(order)
            - cls.charged_back(order)
            - order.calculate_order_total_amount().amount
            + cls.goods_returned(order)
            + cls.chargebacks_returned(order)
        )
        return excess if excess > PAYMENT_AMOUNT_TOLERANCE else _ZERO

    @staticmethod
    def _duplicate_part(claims: QuerySet[RefundAttempt]) -> Decimal:
        """What *claims* hold of the duplicate payment: each one's amount
        less the goods it claimed (``CreditAllocation.goods_claimed``, fixed
        when it was made, after the excess then). A claim for goods takes
        money out of the ledger and adds the same to the goods returned, so
        it leaves the excess where it was: it is on both sides or neither."""
        return sum(
            (
                max(Decimal(claim.amount.amount) - claim.goods, _ZERO)
                for claim in claims.annotate(
                    goods=Coalesce(
                        Sum("allocations__goods_claimed"),
                        _ZERO,
                        output_field=_AMOUNT,
                    )
                )
            ),
            _ZERO,
        )

    @classmethod
    def refundable_excess(
        cls,
        order: Order,
        *,
        before: PaymentTransaction | None = None,
        exclude: Collection[int] = (),
        claims_hold: bool = True,
    ) -> Decimal:
        """The part of a refund that gives back a duplicate payment and not
        the sale: a refund pays the excess back first, so it owes no credit
        document and takes no room on the receipt.

        It is the excess as it stood at the refund's own moment: the ledger
        up to that row (*before*, ``None`` for a refund being claimed now),
        which already holds what every earlier refund took of it, less the
        provider claims (other than *exclude*) made before that moment, by
        how each stands. A claim is judged by when it was MADE, never by
        when its refund row was written:

        * PENDING: its money is spoken for (released, and so not held, with
          ``claims_hold=False``: what the excess would be if every PENDING
          claim were released without a refund, which
          ``credit_allocation.allocate_source`` compares to leave a source
          undecided);
        * SETTLED: its refund took that much of the excess, and it holds it
          in both modes. When its refund row sorts after *before* the ledger
          up to *before* does not hold it, so it is counted here; when the
          row sorts before, the ledger already does;
        * DECLINED: nothing.

        Later money never changes it, so the same refund gets the same
        excess whenever it is allocated. The caller holds the order lock."""
        claims = RefundAttempt.objects.filter(
            order=order, kind=RefundAttemptKind.PROVIDER
        ).exclude(pk__in=exclude)
        pending = settled_after = _ZERO
        if claims_hold:
            live = claims.live()
            if before is not None:
                live = live.filter(created_at__lt=before.created_at)
            pending = cls._duplicate_part(live)
        if before is not None:
            settled_after = cls._duplicate_part(
                claims.filter(
                    Q(refund__created_at__gt=before.created_at)
                    | Q(
                        refund__created_at=before.created_at,
                        refund_id__gte=before.pk,
                    ),
                    status=RefundAttemptStatus.SETTLED,
                    refund__isnull=False,
                    created_at__lt=before.created_at,
                )
            )
        return max(
            cls.excess_held(order, before=before) - pending - settled_after,
            _ZERO,
        )

    @staticmethod
    def _alert_overcharge(
        order: Order, trigger: PaymentTransaction, excess: Money
    ) -> None:
        """Tell staff the customer paid more than the order is for: an
        ERROR log (the monitored channel), a note on the order, and the ops
        email."""
        from emails.send import send_email
        from order.emails import Overcharged
        from order.models.history import OrderHistory

        logger.error(
            "Order %s is overcharged by %s: payment %s (%s) brought what "
            "the ledger holds above what the order is for — refund the "
            "excess; nothing was refunded automatically",
            order.pk,
            excess,
            trigger.provider_reference,
            trigger.provider,
        )
        OrderHistory.log_note(
            order=order,
            note=(
                f"Payment {trigger.provider_reference} ({trigger.provider}) "
                f"means the customer paid {excess} more than the order is "
                "for. Refund the excess."
            ),
        )
        try:
            send_email(
                "ops.overcharged",
                Overcharged(
                    order_id=order.pk,
                    payment_id=trigger.provider_reference,
                    provider=trigger.provider,
                    excess=excess,
                ),
            )
        except Exception:
            logger.exception(
                "Could not send the overcharge alert for order %s", order.pk
            )

    @staticmethod
    def _apply_pending_fee(row: PaymentTransaction) -> None:
        """Move a fee the provider reported before *row* existed onto it."""
        with transaction.atomic():
            pending = (
                PendingPaymentFee.objects.select_for_update()
                .filter(
                    provider=row.provider,
                    provider_reference__iexact=row.provider_reference,
                )
                .first()
            )
            if pending is None:
                return
            PaymentLedger.record_fee(
                provider=pending.provider,
                reference=pending.provider_reference,
                fee=pending.fee,
                source=PaymentFeeSource(pending.fee_source),
            )
            pending.delete()

    @classmethod
    def record_charge(
        cls, order: Order, *, amount: Money, provider: str, reference: str
    ) -> tuple[PaymentTransaction, bool]:
        """Record that *provider* captured *amount* under *reference* (the
        PaymentIntent id, the Viva transaction id)."""
        return cls._record(
            order,
            kind=PaymentTransactionKind.CHARGE,
            amount=amount,
            provider=provider,
            reference=reference,
        )

    @staticmethod
    def record_fee(
        *,
        provider: str,
        reference: str,
        fee: Money,
        source: PaymentFeeSource,
    ) -> PaymentTransaction | None:
        """Write the fee *provider* reported for the movement it knows as
        *reference*, onto that ledger row. A fee for a movement the ledger
        does not hold yet is kept (``PendingPaymentFee``) and written when
        the row is recorded, so a report that arrives first is not lost.
        ``None`` when no row carries the fee now: nothing is invented or
        converted, and a fee in another currency than the row is not written.

        The provider's latest figure replaces an earlier one, so a
        redelivered or corrected report cannot add up twice. It is the only
        update a ledger row ever gets, and it touches the fee columns alone.
        The reference is matched without regard to case, as Viva's transaction
        ids are elsewhere in this module.
        """
        if fee.amount < 0:
            raise ValueError(f"A provider fee is never negative: {fee}")
        with transaction.atomic():
            row = (
                PaymentTransaction.objects.select_for_update()
                .filter(provider=provider, provider_reference__iexact=reference)
                .first()
            )
            if row is None:
                pending = (
                    PendingPaymentFee.objects.select_for_update()
                    .filter(
                        provider=provider, provider_reference__iexact=reference
                    )
                    .first()
                )
                if pending is None:
                    PendingPaymentFee.objects.create(
                        provider=provider,
                        provider_reference=reference,
                        fee=fee,
                        fee_source=source,
                    )
                else:
                    pending.fee = fee
                    pending.fee_source = source
                    pending.save(
                        update_fields=["fee", "fee_currency", "fee_source"]
                    )
                return None
            if row.amount.currency != fee.currency:
                logger.error(
                    "Payment %s %r is %s but its fee is reported in %s: "
                    "fee not recorded",
                    provider,
                    reference,
                    row.amount.currency,
                    fee.currency,
                )
                return None
            row.fee = fee
            row.fee_source = source
            row.save(update_fields=["fee", "fee_currency", "fee_source"])
        return row

    @classmethod
    def record_cod_collection(
        cls, order: Order, *, amount: Money, provider: str, reference: str
    ) -> None:
        """Record that a courier collected *amount* in cash for *order*.

        Nothing is recorded for a zero amount: a cash-on-delivery order
        its deductions cover in full has no cash to collect.
        """
        if amount.amount > 0:
            cls._record(
                order,
                kind=PaymentTransactionKind.COD_COLLECTION,
                amount=amount,
                provider=provider,
                reference=reference,
            )

    @classmethod
    def record_offline_collection(
        cls, order: Order, *, amount: Money, reference: str, description: str
    ) -> tuple[PaymentTransaction, bool]:
        """Record that *amount* arrived off the platform (a bank transfer)
        under the bank's *reference*."""
        return cls._record(
            order,
            kind=PaymentTransactionKind.OFFLINE_COLLECTION,
            amount=amount,
            provider=OFFLINE_TRANSFER_PROVIDER,
            reference=reference,
            description=description[:255],
        )

    @classmethod
    def record_refund(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
        provider: str | None = None,
    ) -> tuple[PaymentTransaction, bool]:
        """Record that *charge* was refunded *amount* under *reference* (the
        provider's refund id), and bring ``order.payment_status`` in line.
        *provider* is who moved the money: the charge's own provider unless
        the refund was made outside it. The ledger row alone: a refund is
        booked, with its attempt, allocation and overcharge flag, by
        ``order.refunds.service.RefundService.book_refund``.

        The status is written here, from the ledger, whoever the writer is,
        so no path decides REFUNDED or PARTIALLY_REFUNDED for itself. A
        refund the ledger already holds (the provider notifies refunds this
        app made, and redelivers events) changes nothing and returns
        ``created=False``.
        """
        row, created = cls._record(
            order,
            kind=PaymentTransactionKind.REFUND,
            amount=amount,
            provider=provider or charge.provider,
            reference=reference,
            charge=charge,
            description=description[:255],
            sync=False,
        )
        if created:
            order.payment_status = cls.refund_status(order)
            order.save(update_fields=["payment_status"])
        return row, created

    @staticmethod
    def settle_attempt(
        attempt: RefundAttempt, refund: PaymentTransaction
    ) -> bool:
        """The ledger holds the refund *attempt* was claimed for. A refund
        row already answering another attempt is not linked twice: this one
        is settled without a link. Returns whether it linked, which decides
        the attempt's allocation (``RefundService.book_refund``)."""
        attempt.status = RefundAttemptStatus.SETTLED
        fields = ["status"]
        linked = (
            not RefundAttempt.objects.filter(refund=refund)
            .exclude(pk=attempt.pk)
            .exists()
        )
        if linked:
            attempt.refund = refund
            fields.append("refund")
        attempt.save(update_fields=fields)
        return linked

    @classmethod
    def record_refund_reversal(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
    ) -> tuple[PaymentTransaction, bool]:
        """Record that a refund the ledger counted was reported failed by
        the provider (*reference* is the provider's refund id): the money
        was never paid back, so it counts as held again, and
        ``order.payment_status`` is re-derived. Nothing is written for a
        refund already reversed (providers redeliver) or when the ledger
        holds no refund on *charge* to reverse. The ledger row alone: the
        allocation and the overcharge flag follow in
        ``RefundService.book_refund_reversal``."""
        existing = PaymentTransaction.objects.filter(
            provider=charge.provider,
            provider_reference=reference,
            kind=PaymentTransactionKind.REFUND_REVERSAL,
        ).first()
        if existing is not None:
            return existing, False
        reversible = cls.refunded_on(charge)
        if reversible <= 0:
            raise ValueError(
                f"Payment {charge.provider_reference} holds no refund to "
                f"reverse for {reference}"
            )
        row, created = cls._record(
            order,
            kind=PaymentTransactionKind.REFUND_REVERSAL,
            amount=Money(
                min(amount.amount, reversible), charge.amount.currency
            ),
            provider=charge.provider,
            reference=reference,
            charge=charge,
            description=description[:255],
            sync=False,
        )
        if created:
            order.payment_status = cls.refund_status(order)
            order.save(update_fields=["payment_status"])
        return row, created

    @staticmethod
    def left_on(charge: PaymentTransaction) -> Decimal:
        """What is still in this one payment: captured minus what refunds
        and chargebacks took out of it."""
        return (
            charge.amount.amount
            - charge.refunds.aggregate(total=_taken_out())["total"]
        )

    @classmethod
    def record_chargeback(
        cls,
        order: Order,
        *,
        charge: PaymentTransaction,
        amount: Money,
        reference: str,
        description: str = "",
    ) -> ChargebackOutcome:
        """Record that a lost dispute took *amount* back out of *charge*,
        keyed on the provider's dispute id *reference*.

        Never more than the payment still holds: *amount* is capped at what
        is left of *charge* (:meth:`left_on`), because money already refunded
        or charged back cannot be taken again. Stripe reports the disputed
        amount, which should fit; Viva reports only the whole sale, so a
        payment partly refunded before the dispute is capped. A cap is
        logged. When nothing is left no row is written
        (``row`` is ``None``): the caller still tells staff.

        The money is gone, so it leaves what can be refunded: staff cannot
        refund it a second time. ``payment_status`` is NOT touched and
        ``order_refunded`` is NOT sent: nothing was paid back to the
        customer, so there is no refund email, no Meta ``Refund`` event and
        no gift-card release. The one side effect is
        ``order_charged_back``, sent when a row is new, which the loyalty
        app answers by reversing the points once refunds and chargebacks
        cover the whole payment. A dispute the ledger already holds
        (providers redeliver) changes nothing and returns ``created=False``.
        """
        left = cls.left_on(charge)
        returned = charge.amount.amount - left
        existing = PaymentTransaction.objects.filter(
            provider=charge.provider,
            provider_reference=reference,
            kind=PaymentTransactionKind.CHARGEBACK,
        ).first()
        if existing is not None:
            return ChargebackOutcome(
                existing, False, amount, existing.amount, returned
            )

        recorded = Money(
            max(min(amount.amount, left), _ZERO), charge.amount.currency
        )
        if recorded.amount < amount.amount:
            logger.warning(
                "Chargeback %s of %s on order %s exceeds the %s left on "
                "payment %s: recording %s",
                reference,
                amount,
                order.pk,
                left,
                charge.provider_reference,
                recorded,
            )
        if recorded.amount <= 0:
            return ChargebackOutcome(None, False, amount, recorded, returned)

        row, created = cls._record(
            order,
            kind=PaymentTransactionKind.CHARGEBACK,
            amount=recorded,
            provider=charge.provider,
            reference=reference,
            charge=charge,
            description=description[:255],
        )
        if created:
            order_charged_back.send(
                sender=type(order),
                order=order,
                amount=recorded,
                chargeback=row,
            )
        return ChargebackOutcome(row, created, amount, recorded, returned)

    @staticmethod
    def cod_refund_reference(
        order: Order, collection: PaymentTransaction, reference: str
    ) -> str:
        """The ledger key of a refund of *collection* paid back under
        *reference* (a bank transfer id): scoped to the order and the
        collection, so one transfer id cannot be booked twice against the
        same cash and two orders can never collide on it."""
        return f"order-{order.pk}-{collection.pk}-{reference}"

    @classmethod
    def has_cod_refund(
        cls, order: Order, collection: PaymentTransaction, reference: str
    ) -> bool:
        """Whether *collection* was already refunded under *reference*."""
        return PaymentTransaction.objects.filter(
            provider=MANUAL_REFUND_PROVIDER,
            kind=PaymentTransactionKind.REFUND,
            provider_reference=cls.cod_refund_reference(
                order, collection, reference
            ),
        ).exists()

    @classmethod
    def ensure_charge(
        cls,
        order: Order,
        *,
        provider_code: str,
        payment_id: str,
        reported: tuple[PaymentStatus, dict[str, Any]] | None = None,
    ) -> PaymentTransaction | None:
        """The ledger's CHARGE for *payment_id*, read from the provider and
        recorded when the ledger has none yet.

        Charges are recorded where a provider confirms them (the payment
        webhooks), but an order can be paid without that row: the payment
        settled while the previous release was still serving, or the
        order was created from an already-succeeded intent and its webhook
        never reached it. The first refund that needs the capture reads it
        from the provider once; from then on the ledger answers.
        *reported* is the provider's ``get_payment_status`` answer when the
        caller has read it already.

        ``None`` when the provider cannot confirm a capture (it has logged
        why): nothing is recorded and the caller refuses.
        """
        from order.payments.payment import (
            get_payment_provider,
            get_payment_provider_class,
            provider_amount,
        )

        existing = PaymentTransaction.objects.filter(
            order=order,
            kind=PaymentTransactionKind.CHARGE,
            provider=provider_code,
            provider_reference=payment_id,
        ).first()
        if existing is not None:
            return existing

        if reported is None:
            try:
                reported = get_payment_provider(
                    provider_code
                ).get_payment_status(payment_id)
            except PaymentStatusUnavailableError:
                # The provider logged why; nothing is known about the
                # capture.
                return None
        status, data = reported
        captured = provider_amount(data.get("amount"))
        # A capture is a positive amount: a refund (negative) named as the
        # payment is none.
        if (
            not get_payment_provider_class(provider_code).captured(status, data)
            or captured is None
            or captured <= 0
        ):
            logger.error(
                "Payment %s %s cannot be recorded as captured for order %s: "
                "provider says %s",
                provider_code,
                payment_id,
                order.pk,
                status,
            )
            return None
        row, _created = cls.record_charge(
            order,
            amount=Money(
                captured, data.get("currency") or order.amount_due.currency
            ),
            provider=provider_code,
            reference=payment_id,
        )
        return row
