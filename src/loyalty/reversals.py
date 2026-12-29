"""What a refund took back from an order's loyalty points and referral rewards.

Read from the ledger rows that ``LoyaltyService.reverse_order_points`` and
``loyalty.referrals.take_back`` actually wrote, never recalculated from the
order's items or current settings: a clamped reversal, a deleted account, a
partial refund, a guest order or a store without loyalty each show up here as
the exact numbers taken back (0 when nothing was).
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db.models import Sum
from django.utils.translation import gettext, ngettext

from loyalty.enum import TransactionType
from loyalty.models.referral import ReferralReward
from loyalty.models.transaction import PointsTransaction
from order.models.order import Order


@dataclass(frozen=True, slots=True)
class ReversedOrderPoints:
    """Points actually taken back for one order."""

    #: Earned points and new-customer bonus reversed on the order's ledger.
    order_points: int = 0
    #: Referral welcome points taken back from the invited friend.
    friend_referral_points: int = 0
    #: Referral reward points taken back from the customer who invited them.
    referrer_referral_points: int = 0

    @property
    def any_taken(self) -> bool:
        return bool(
            self.order_points
            or self.friend_referral_points
            or self.referrer_referral_points
        )


def points_taken_back_for_order(order: Order | int) -> ReversedOrderPoints:
    """The points actually taken back for *order*, read from its ledger rows
    and its referral reward row."""
    order_id = order.pk if isinstance(order, Order) else order
    order_points = -(
        PointsTransaction.objects.filter(
            reference_order_id=order_id,
            transaction_type=TransactionType.ADJUST,
            points__lt=0,
        ).aggregate(total=Sum("points"))["total"]
        or 0
    )
    referral_totals = ReferralReward.objects.filter(
        order_id=order_id,
        taken_back_at__isnull=False,
    ).aggregate(
        friend=Sum("friend_points_taken_back", default=0),
        referrer=Sum("referrer_points_taken_back", default=0),
    )
    return ReversedOrderPoints(
        order_points=order_points,
        friend_referral_points=referral_totals["friend"],
        referrer_referral_points=referral_totals["referrer"],
    )


def describe_taken_back_points(taken: ReversedOrderPoints) -> str:
    """Plain-words note for staff when a failed refund's earlier reversal
    took back loyalty points or referral rewards for the order. Empty when
    nothing was taken back."""
    parts: list[str] = []
    if taken.order_points:
        parts.append(
            ngettext(
                "%(points)d order point",
                "%(points)d order points",
                taken.order_points,
            )
            % {"points": taken.order_points}
        )
    if taken.friend_referral_points:
        parts.append(
            ngettext(
                "%(points)d referral point from the customer",
                "%(points)d referral points from the customer",
                taken.friend_referral_points,
            )
            % {"points": taken.friend_referral_points}
        )
    if taken.referrer_referral_points:
        parts.append(
            ngettext(
                "%(points)d referral point from the referrer",
                "%(points)d referral points from the referrer",
                taken.referrer_referral_points,
            )
            % {"points": taken.referrer_referral_points}
        )
    if not parts:
        return ""
    return gettext(
        "Loyalty points taken back for this order: %(items)s. They are not "
        "given again by themselves. If the customer keeps the goods and is "
        "not paid back, ask the platform team to add them, once you have "
        "checked that it was not done already."
    ) % {"items": ", ".join(parts)}
