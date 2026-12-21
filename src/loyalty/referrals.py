"""Referral rewards: a shopper invites a friend, both earn points.

- **The code.** One per account, made when it is first asked for
  (:func:`code_for`).
- **The signup.** The storefront sends the code of the link the friend
  opened with the request that creates the account
  (``loyalty.signals.record_referral_at_signup``), and
  :func:`record_signup` keeps who invited them, once.
- **The reward.** When an order of the friend completes, :func:`settle`
  pays both, as ``BONUS`` transactions, or records why it did not.
- **The refund.** :func:`take_back` takes the referrer's points back when
  the paying order's money is returned in full. The friend's hang off the
  order, so ``LoyaltyService.reverse_order_points`` takes them back with
  the order's other points.

A referrer never learns who their friends are: the points they earn name no
order and no person, and :func:`summary` gives counts alone.

Off (both amounts 0, the default) nothing is recorded, paid or shown. The
whole rule: ``docs/loyalty-referrals.md``.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from allauth.account.models import EmailAddress
from django.db import transaction
from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone

from core.greeklish import greek_to_greeklish
from core.store_settings import store_settings
from core.utils.codes import random_code
from core.utils.email import fold_mailbox
from core.utils.tenant_urls import get_tenant_frontend_url
from loyalty.enum import ReferralRefusal, TransactionType
from loyalty.models.referral import Referral, ReferralCode, ReferralReward
from loyalty.models.transaction import PointsTransaction
from loyalty.services import LoyaltyService, reversal_due
from order.enum.status import OrderStatus
from order.models.order import Order
from shipping.enum.shipping_kind import ShippingKind
from user.models.account import UserAccount
from user.models.address import UserAddress

logger = logging.getLogger(__name__)

#: 32 letters to the tenth power: a code cannot be found by trying.
CODE_LENGTH = 10

#: The query parameter a share link carries the code in.
SHARE_PARAMETER = "ref"

_SETTINGS = (
    "LOYALTY_REFERRAL_REFERRER_POINTS",
    "LOYALTY_REFERRAL_FRIEND_POINTS",
    "LOYALTY_REFERRAL_MAX_FRIENDS",
)


@dataclass(frozen=True, slots=True)
class ReferralTerms:
    """What the store pays for a friend, and for how many friends."""

    referrer_points: int
    friend_points: int
    max_friends: int


def current_terms() -> ReferralTerms | None:
    """The store's terms, or ``None`` while referral rewards are off: the
    loyalty programme is off, or both amounts are 0.

    A negative amount cannot be paid, so it reads as off too.
    """
    if not LoyaltyService.is_enabled():
        return None
    values = store_settings(_SETTINGS)
    terms = ReferralTerms(
        referrer_points=values["LOYALTY_REFERRAL_REFERRER_POINTS"],
        friend_points=values["LOYALTY_REFERRAL_FRIEND_POINTS"],
        max_friends=values["LOYALTY_REFERRAL_MAX_FRIENDS"],
    )
    amounts = (terms.referrer_points, terms.friend_points)
    if min(amounts) < 0 or not any(amounts):
        return None
    return terms


def code_for(user: UserAccount) -> str:
    """*user*'s code, made now when they have none."""
    row, _created = ReferralCode.objects.get_or_create(
        user=user, defaults={"code": random_code(CODE_LENGTH)}
    )
    return row.code


def summary(user: UserAccount, *, language: str) -> dict[str, Any]:
    """*user*'s code, the link that carries it and what it has earned.

    Only what still stands: a reward taken back is not counted. Never who
    the friends are, nor how many signed up without ordering, which would
    tell the one person invited apart.
    """
    code = code_for(user)
    earned = _standing_rewards(user).aggregate(
        friends=Count("pk"), points=Sum("referrer_points", default=0)
    )
    signup = get_tenant_frontend_url("/account/signup", language=language)
    return {
        "code": code,
        "share_url": f"{signup}?{SHARE_PARAMETER}={code}",
        "rewarded_friends": earned["friends"],
        "points_earned": earned["points"],
    }


def record_signup(friend: UserAccount, code: str) -> None:
    """Keep that *friend* signed up with *code*: the first time only, and
    not for a code nobody has or their own.
    """
    if current_terms() is None:
        return
    referrer_id = (
        ReferralCode.objects.filter(
            code=code.strip().upper(), user__is_active=True
        )
        .values_list("user_id", flat=True)
        .first()
    )
    if referrer_id is None or referrer_id == friend.pk:
        logger.info(
            "Referral code at signup not used: unknown or the account's own",
            extra={"user_id": friend.pk},
        )
        return
    Referral.objects.get_or_create(
        friend=friend, defaults={"referrer_id": referrer_id}
    )


@transaction.atomic
def settle(friend_id: int) -> ReferralReward | None:
    """Decide the reward of the referral that brought *friend_id*, now that
    an order of theirs has completed. ``None`` when nothing is decided:
    nobody invited them, it was decided already, or rewards are off.

    Decided once, for good (the constraint on ``ReferralReward.referral``),
    on the earliest of their completed orders, so two orders completing at
    the same moment are judged alike whichever task runs first.
    """
    referral = Referral.objects.filter(
        friend_id=friend_id, reward__isnull=True
    ).first()
    if referral is None:
        return None
    terms = current_terms()
    if terms is None:
        return None

    # Both accounts, in one order for every caller. The friend's lock is
    # the one a reversal of their order waits for, the referrer's keeps
    # two friends from passing the limit together.
    accounts = {
        account.pk: account
        for account in UserAccount.objects.select_for_update()
        .filter(pk__in=filter(None, (friend_id, referral.referrer_id)))
        .order_by("pk")
    }
    friend = accounts.get(friend_id)
    if friend is None:
        return None
    referrer = accounts.get(referral.referrer_id or 0)

    emails = _verified_emails(friend)
    order = (
        _orders_of(friend, emails)
        .filter(status=OrderStatus.COMPLETED)
        .order_by("created_at", "pk")
        .first()
    )
    if order is None:
        return None

    if referrer is None:
        # Nobody left to compare the friend with.
        refusal = ReferralRefusal.REFERRER_GONE
    else:
        refusal = _refusal(referral, friend, referrer, emails, order)
        if not refusal and _limit_reached(referrer, terms):
            refusal = ReferralRefusal.REFERRER_LIMIT
    referrer_points = 0 if refusal else terms.referrer_points
    # The limit is the referrer's: the friend was promised their points.
    friend_points = (
        terms.friend_points
        if refusal in {"", ReferralRefusal.REFERRER_LIMIT}
        else 0
    )

    reward, created = ReferralReward.objects.get_or_create(
        referral=referral,
        defaults={
            "order": order,
            "referrer_points": referrer_points,
            "friend_points": friend_points,
            "refusal": refusal,
        },
    )
    if not created:
        return None
    if referrer_points:
        # No ``reference_order``: the referrer reads their own
        # transactions, and the order is the friend's.
        PointsTransaction.objects.create(
            user=referrer,
            points=referrer_points,
            transaction_type=TransactionType.BONUS,
            description="Referral reward",
        )
    if friend_points:
        PointsTransaction.objects.create(
            user=friend,
            points=friend_points,
            transaction_type=TransactionType.BONUS,
            reference_order=order,
            description="Referral welcome reward",
        )
    logger.info(
        "Referral settled",
        extra={
            "referral_id": referral.pk,
            "order_id": order.pk,
            "refusal": str(refusal),
        },
    )
    return reward


@transaction.atomic
def take_back(order_id: int) -> int:
    """Take the referrer's points back: *order_id*, which paid them, has
    been refunded in full. Returns what was taken.

    Call it after ``LoyaltyService.reverse_order_points``, which takes the
    friend's points back and waits for the friend's lock: a reward being
    paid meanwhile is committed by then, and one judged later sees the
    refund and pays nothing.
    """
    reward = (
        ReferralReward.objects.filter(order_id=order_id)
        .exclude(referrer_points=0, friend_points=0)
        .select_related("referral")
        .first()
    )
    if reward is None:
        return 0
    referrer = (
        UserAccount.objects.select_for_update()
        .filter(pk=reward.referral.referrer_id)
        .first()
    )
    if not ReferralReward.objects.filter(
        pk=reward.pk, taken_back_at__isnull=True
    ).update(taken_back_at=timezone.now(), updated_at=timezone.now()):
        return 0
    if referrer is None or not reward.referrer_points:
        return 0
    return LoyaltyService.take_back_bonus(
        referrer,
        reward.referrer_points,
        description="Referral reward taken back",
    )


def paid_for(order_id: int) -> bool:
    """Whether *order_id* paid a referral reward that still stands."""
    return ReferralReward.objects.filter(
        order_id=order_id, referrer_points__gt=0, taken_back_at__isnull=True
    ).exists()


def _standing_rewards(referrer: UserAccount) -> QuerySet[ReferralReward]:
    return ReferralReward.objects.filter(
        referral__referrer=referrer,
        referrer_points__gt=0,
        taken_back_at__isnull=True,
    )


def _limit_reached(referrer: UserAccount, terms: ReferralTerms) -> bool:
    """Whether *referrer* was rewarded for as many friends as the store
    allows; nothing to limit while the store pays the friend alone."""
    return (
        terms.referrer_points > 0
        and _standing_rewards(referrer).count() >= terms.max_friends
    )


def _verified_emails(user: UserAccount) -> list[str]:
    return list(
        EmailAddress.objects.filter(user=user, verified=True).values_list(
            "email", flat=True
        )
    )


def _orders_of(friend: UserAccount, emails: list[str]) -> QuerySet[Order]:
    """Every order of the person behind *friend*: the account's, and those
    placed with one of *emails* as a guest or under another account.
    Deleted ones too: staff hiding an order does not undo the purchase."""
    theirs = Q(user=friend)
    for email in emails:
        theirs |= Q(email__same_mailbox=email)
    return Order.objects.all_with_deleted().filter(theirs)


def _refusal(
    referral: Referral,
    friend: UserAccount,
    referrer: UserAccount,
    emails: list[str],
    order: Order,
) -> ReferralRefusal | str:
    """Why *order* pays nothing, or ``""``. A friend with no verified
    address is refused: nothing proves who they are."""
    if not emails:
        return ReferralRefusal.UNVERIFIED_EMAIL
    used = [*emails, order.email]
    if {fold_mailbox(email) for email in used} & {
        fold_mailbox(email)
        for email in (*_verified_emails(referrer), referrer.email)
    }:
        return ReferralRefusal.SAME_EMAIL
    if (
        # Someone's first order, made without this account.
        order.user_id != friend.pk
        # A purchase from before the invitation, whoever's account holds
        # it now: a guest's orders join the account at its verification
        # (``order.guest_claim``) with the date they were placed. A
        # canceled checkout is no purchase.
        or _orders_of(friend, used)
        .filter(created_at__lt=referral.created_at)
        .exclude(status=OrderStatus.CANCELED)
        .exists()
    ):
        return ReferralRefusal.EXISTING_CUSTOMER
    if _delivered_to_the_referrer(order, referrer):
        return ReferralRefusal.SAME_ADDRESS
    if reversal_due(order.pk):
        return ReferralRefusal.ORDER_REFUNDED
    if LoyaltyService.wholesale_blocks_accrual(order):
        return ReferralRefusal.WHOLESALE_ORDER
    return ""


def _delivered_to_the_referrer(order: Order, referrer: UserAccount) -> bool:
    """Whether *order* went to an address the referrer saved or ordered to.

    A locker or a carrier's shop is nobody's address: neighbours share it,
    so an order collected from one is compared with nothing, and one of the
    referrer's collected from one says nothing about where they live.
    """
    if order.shipping_kind == ShippingKind.PICKUP_POINT:
        return False
    fields = ("country_id", "zipcode", "street", "street_number")
    theirs = {
        _address_key(*row)
        for rows in (
            UserAddress.objects.filter(user=referrer),
            Order.objects.all_with_deleted()
            .filter(user=referrer)
            .exclude(shipping_kind=ShippingKind.PICKUP_POINT),
        )
        for row in rows.order_by().values_list(*fields).distinct()
    }
    return (
        _address_key(
            order.country_id, order.zipcode, order.street, order.street_number
        )
        in theirs
    )


def _address_key(
    country: str | None, zipcode: str, street: str, street_number: str
) -> tuple[str | None, str, frozenset[str]]:
    """An address as two spellings of it share it: "Ερμού 12", "ΕΡΜΟΥ" with
    the number "12" and "Ermou 12" are one. The flat, the floor and the
    city are left out: the first two are free to change without the parcel
    going elsewhere, and the postcode already says the third."""
    line = unicodedata.normalize("NFC", f"{street} {street_number}")
    latin = unicodedata.normalize("NFKD", greek_to_greeklish(line))
    bare = "".join(char for char in latin if not unicodedata.combining(char))
    return (
        country,
        "".join(zipcode.split()).casefold(),
        frozenset(re.findall(r"\w+", bare.casefold())),
    )
