"""What an order paid with gift cards and loyalty points, and how much of it
has gone back.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from django.db.models import (
    Sum,
)
from django.db.models.functions import Coalesce
from djmoney.money import Money

from giftcard.enum import GiftCardTransactionKind
from giftcard.models import GiftCardTransaction
from loyalty.enum import TransactionType
from loyalty.models.transaction import PointsTransaction
from order.models.order import Order
from order.models.refund_attempt import (
    RefundAttempt,
    RefundAttemptKind,
)
from order.payments.ledger_sums import ZERO, rows_total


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
        return max(self.gift_card_total - self.gift_card_returned, ZERO)

    @property
    def points_left(self) -> int:
        return max(self.points_spent - self.points_restored, 0)

    @property
    def points_value_left(self) -> Decimal:
        if not self.points_spent:
            return ZERO
        return (
            self.points_value * self.points_left / self.points_spent
        ).quantize(Decimal("0.01"))

    def points_worth(self, points: int) -> Decimal:
        """What the next *points* to go back are worth: what they take off
        :attr:`points_value_left`, so that every refund's share adds up to
        the order's loyalty discount to the cent."""
        after = self._replace(points_restored=self.points_restored + points)
        return self.points_value_left - after.points_value_left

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
            else ZERO
        )


class StoredValues:
    @staticmethod
    def stored_value(
        order: Order, *, before: datetime | None = None
    ) -> StoredValue:
        """What *order* paid with gift cards and points, and what has gone
        back (:class:`StoredValue`). With *before*, what had gone back by
        that moment."""

        cut = {} if before is None else {"created_at__lt": before}

        def gift_card(kind) -> Decimal:
            return GiftCardTransaction.objects.filter(
                order=order, kind=kind, **cut
            ).aggregate(total=Coalesce(Sum("amount"), ZERO))["total"]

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
                else ZERO
            ),
            gift_card_returned=(
                gift_card(GiftCardTransactionKind.REFUND_CREDIT)
                if has_gift_card
                else ZERO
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
        cent or point is lost to rounding). The two are never worth less than
        *amount*: what whole points fall short of goes onto the gift cards,
        and one more point is returned only where the cards have no room for
        it. The one rule, read when a refund is claimed (the gift-card part
        is what owes a credit document) and again when it is executed."""
        left = stored.left
        amount = min(amount, left)
        if amount >= left:
            return stored.gift_card_left, stored.points_left
        gift_card = (amount * stored.gift_card_left / left).quantize(
            Decimal("0.01"), rounding="ROUND_DOWN"
        )
        if not stored.points_value_left:
            return min(amount, stored.gift_card_left), 0
        points = min(
            int(
                stored.points_spent * (amount - gift_card) / stored.points_value
            ),
            stored.points_left,
        )
        gift_card = min(
            max(amount - stored.points_worth(points), ZERO),
            stored.gift_card_left,
        )
        while gift_card + stored.points_worth(points) < amount:
            points += 1
        return gift_card, points

    @staticmethod
    def stored_gift_card_returned_by(attempt: RefundAttempt) -> Decimal:
        """What *attempt* put back onto gift cards: the part of a stored
        value refund that is payment the receipt holds (points are a
        discount)."""

        return GiftCardTransaction.objects.filter(
            refund_attempt=attempt
        ).aggregate(total=Coalesce(Sum("amount"), ZERO))["total"]

    @staticmethod
    def stored_returned_by(order: Order, attempt: RefundAttempt) -> Money:
        """What *attempt* actually put back onto gift cards and points, read
        from the rows that name it. Not the amount it claimed: a cancel or a
        racing refund may have returned part of it first, and the ledgers
        only credit what is still owed. Its points are worth what they were
        when they went back, after the ones restored before them
        (:meth:`StoredValue.points_worth`), as the split that chose them
        counted."""

        value = StoredValues.stored_gift_card_returned_by(attempt)
        restored = PointsTransaction.objects.filter(refund_attempt=attempt)
        first = restored.order_by("pk").first()
        if first is not None:
            before = PointsTransaction.objects.filter(
                reference_order=order,
                transaction_type=TransactionType.ADJUST,
                points__gt=0,
                pk__lt=first.pk,
            ).aggregate(total=Coalesce(Sum("points"), 0))["total"]
            points = restored.aggregate(total=Sum("points"))["total"]
            value += (
                StoredValues.stored_value(order)
                ._replace(points_restored=before)
                .points_worth(points)
            )
        return Money(value, attempt.amount.currency)

    @staticmethod
    def stored_returned_at(attempt: RefundAttempt) -> datetime | None:
        """When *attempt* put value back: the first row that names it (the
        same clock ``stored_value(before=...)`` cuts by)."""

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
        held = rows_total(
            RefundAttempt.objects.live().filter(
                order=order, kind=RefundAttemptKind.STORED_VALUE
            )
        )
        return max(cls.stored_value(order).left - held, ZERO)
