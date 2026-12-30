"""Referral rewards: a shopper invites a friend, both earn points.

- **The code.** One per account, made when it is first asked for
  (:func:`code_for`).
- **The signup.** The storefront sends the code of the link the friend
  opened with the request that creates the account, or that proves its
  address in another session (:func:`record_from_request`), and
  :func:`record_signup` keeps who invited them, once.
- **The reward.** When an order of the friend completes, :func:`settle`
  pays both, as ``BONUS`` transactions, or records why it did not.
- **The refund.** :func:`take_back` takes both rewards back when the paying
  order's money is returned in full, and keeps how much it really took.

A referrer never learns who their friends are: the points they earn name no
order and no person, and :func:`summary` gives counts alone.

Off (the friend's points are 0, the default) nothing is recorded, paid or
shown (:func:`current_terms`). The whole rule: ``docs/loyalty-referrals.md``.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet, Sum
from django.http import HttpRequest
from django.utils import timezone

from core.greeklish import greek_to_greeklish
from core.store_settings import store_settings
from core.utils.codes import random_code
from core.utils.email import fold_mailbox
from core.utils.tenant_urls import get_tenant_frontend_url
from country.address import split_street_line
from loyalty import descriptions
from loyalty.enum import ReferralRefusal
from loyalty.models.referral import Referral, ReferralCode, ReferralReward
from loyalty.services import LoyaltyService, sale_undone
from order.enum.payment_transaction import PaymentTransactionKind
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from order.models.payment_transaction import PaymentTransaction
from order.payments.payment_ledger import PaymentLedger
from shipping.enum.shipping_kind import ShippingKind
from user.models.account import UserAccount
from user.models.address import UserAddress

logger = logging.getLogger(__name__)

#: 32 letters to the tenth power: a code cannot be found by trying.
CODE_LENGTH = 10

#: The query parameter a share link carries the code in.
SHARE_PARAMETER = "ref"

#: The header the storefront sends the code of the opened link in, with
#: every request that can create an account or prove its address.
CODE_HEADER = "X-Referral-Code"

_SETTINGS = (
    "LOYALTY_REFERRAL_REFERRER_POINTS",
    "LOYALTY_REFERRAL_FRIEND_POINTS",
    "LOYALTY_REFERRAL_MAX_FRIENDS",
)


#: Country, postcode, and the words of the street and its number.
type AddressKey = tuple[str | None, str, frozenset[str]]


@dataclass(frozen=True, slots=True)
class ReferralTerms:
    """What the store pays for a friend, and for how many friends."""

    referrer_points: int
    friend_points: int
    max_friends: int


def current_terms() -> ReferralTerms | None:
    """The store's terms, or ``None`` while referral rewards are off: the
    loyalty programme is off, or the invited friend earns nothing. The one
    rule: the code and its page, the signup and the payment all ask it.

    The friend's points decide because the storefront keeps the code of the
    link before the visitor chose any cookies. That is allowed for a reward
    the visitor asked for, not for one that only the referrer would get.
    """
    if not LoyaltyService.is_enabled():
        return None
    values = store_settings(_SETTINGS)
    terms = ReferralTerms(
        referrer_points=values["LOYALTY_REFERRAL_REFERRER_POINTS"],
        friend_points=values["LOYALTY_REFERRAL_FRIEND_POINTS"],
        max_friends=values["LOYALTY_REFERRAL_MAX_FRIENDS"],
    )
    if terms.friend_points == 0:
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

    Only what the shopper still has of it: points taken back are not
    counted, nor a friend whose points all were. Never who the friends
    are, nor how many signed up without ordering, which would tell the one
    person invited apart.
    """
    code = code_for(user)
    kept = F("referrer_points") - F("referrer_points_taken_back")
    earned = (
        _paid_by(user)
        .filter(referrer_points__gt=F("referrer_points_taken_back"))
        .aggregate(friends=Count("pk"), points=Sum(kept, default=0))
    )
    signup = get_tenant_frontend_url("/account/signup", language=language)
    return {
        "code": code,
        "share_url": f"{signup}?{SHARE_PARAMETER}={code}",
        "rewarded_friends": earned["friends"],
        "points_earned": earned["points"],
    }


def record_from_request(
    request: HttpRequest | None, friend: UserAccount
) -> None:
    """Keep whose code *request* carries (``CODE_HEADER``) for the account
    it made, or whose address it proved.

    A referral never stops a signup: a code nobody has is ignored, and a
    failure is logged and rolled back on its own. No request (an account
    made by a command) means no code.
    """
    code = request.headers.get(CODE_HEADER) if request else None
    if not code:
        return
    try:
        with transaction.atomic():
            record_signup(friend, code)
    except Exception:
        logger.exception(
            "Failed to record the referral of account %s", friend.pk
        )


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
    nobody invited them, it was decided already, rewards are off, or no order
    decides it yet (:func:`_first_order`).

    Decided once, for good (the constraint on ``ReferralReward.referral``).
    """
    referral = Referral.objects.filter(
        friend_id=friend_id, reward__isnull=True
    ).first()
    if referral is None:
        return None
    terms = current_terms()
    if terms is None:
        return None

    # The friend's lock is the one a reversal of their order waits for; the
    # referrer's keeps two friends from passing the limit, or sharing an
    # address, unseen by each other.
    accounts = _lock_accounts(friend_id, referral.referrer_id)
    friend = accounts.get(friend_id)
    if friend is None:
        return None
    referrer = accounts.get(referral.referrer_id or 0)

    emails = _verified_emails(friend)
    order = _first_order(friend, emails)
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
    # Neither row names the order. The referrer reads their own
    # transactions, and the order is the friend's; and what names an order
    # is reversed with it (``reverse_order_points``), while both rewards are
    # taken back by ``take_back``, which keeps how much came back.
    for account, points, description in (
        (referrer, referrer_points, descriptions.REFERRAL_REWARD),
        (friend, friend_points, descriptions.REFERRAL_WELCOME),
    ):
        if account is not None and points:
            LoyaltyService.grant_bonus(
                account, points, description=description, transaction_id=uuid4()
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
    """Take both rewards back: *order_id*, which paid them, has been
    refunded in full. Nothing when its sale stands by now
    (``loyalty.services.sale_undone``). Returns what was taken, which the row keeps too: a
    store that keeps refunds from taking a balance below zero gets back
    only what each account still has.

    Call it after ``LoyaltyService.reverse_undone_order``, which waits for
    the friend's lock: a reward being paid meanwhile is committed by then,
    and one decided later passes the refunded order over.
    """
    paid = (
        ReferralReward.objects.filter(order_id=order_id)
        .exclude(referrer_points=0, friend_points=0)
        .select_related("referral", "order")
        .first()
    )
    if paid is None:
        return 0
    referral = paid.referral
    accounts = _lock_accounts(referral.friend_id, referral.referrer_id)
    reward = ReferralReward.objects.select_for_update().get(pk=paid.pk)
    if reward.taken_back_at or not sale_undone(paid.order):
        return 0
    reward.taken_back_at = timezone.now()
    # A deleted account gives nothing back.
    if friend := accounts.get(referral.friend_id or 0):
        reward.friend_points_taken_back = LoyaltyService.take_back_bonus(
            friend,
            reward.friend_points,
            description=descriptions.REFERRAL_WELCOME_TAKEN_BACK,
        )
    if referrer := accounts.get(referral.referrer_id or 0):
        reward.referrer_points_taken_back = LoyaltyService.take_back_bonus(
            referrer,
            reward.referrer_points,
            description=descriptions.REFERRAL_REWARD_TAKEN_BACK,
        )
    reward.save(
        update_fields=[
            "taken_back_at",
            "friend_points_taken_back",
            "referrer_points_taken_back",
            "updated_at",
        ]
    )
    return reward.friend_points_taken_back + reward.referrer_points_taken_back


def paid_for(order_id: int) -> bool:
    """Whether *order_id* paid a referrer who was not asked to give the
    points back yet."""
    return ReferralReward.objects.filter(
        order_id=order_id, referrer_points__gt=0, taken_back_at__isnull=True
    ).exists()


def _lock_accounts(*ids: int | None) -> dict[int, UserAccount]:
    """The accounts still there, locked in one order for every caller."""
    return {
        account.pk: account
        for account in UserAccount.objects.select_for_update()
        .filter(pk__in=[pk for pk in ids if pk is not None])
        .order_by("pk")
    }


def _paid_by(referrer: UserAccount) -> QuerySet[ReferralReward]:
    """The rewards that gave *referrer* points."""
    return ReferralReward.objects.filter(
        referral__referrer=referrer, referrer_points__gt=0
    )


def _limit_reached(referrer: UserAccount, terms: ReferralTerms) -> bool:
    """Whether *referrer* was rewarded for as many friends as the store
    allows; nothing to limit while the store pays the friend alone.

    A place is free again only when every point of its reward came back,
    the friend's too: points already spent, or gone with a deleted account,
    were given for good."""
    if not terms.referrer_points:
        return False
    given = _paid_by(referrer).exclude(
        referrer_points_taken_back=F("referrer_points"),
        friend_points_taken_back=F("friend_points"),
    )
    return given.count() >= terms.max_friends


def _verified_emails(user: UserAccount) -> list[str]:
    return list(
        EmailAddress.objects.filter(user=user, verified=True).values_list(
            "email", flat=True
        )
    )


def _orders_of(friend: UserAccount, emails: list[str]) -> QuerySet[Order]:
    """Every order of the person behind *friend*: the account's, and those
    placed with one of *emails* as a guest or under another account."""
    theirs = Q(user=friend)
    for email in emails:
        theirs |= Q(email__same_mailbox=email)
    return Order.objects.filter(theirs)


def _first_order(friend: UserAccount, emails: list[str]) -> Order | None:
    """The order that decides the referral of *friend*: the earliest of their
    completed ones, so two completing at the same moment are judged alike
    whichever task runs first. One that was refunded, in part or in full, is
    passed over: it pays nothing, and refusing the referral for it, which is
    for good, would take the reward from the orders after it. Not one that also
    lost a dispute: that refuses it, whatever was refunded."""
    disputes_lost = PaymentTransaction.objects.filter(
        order=OuterRef("pk"), kind=PaymentTransactionKind.CHARGEBACK
    )
    return (
        _orders_of(friend, emails)
        .filter(status=OrderStatus.COMPLETED)
        .exclude(
            ~Exists(disputes_lost),
            payment_status__in=(
                PaymentStatus.PARTIALLY_REFUNDED,
                PaymentStatus.REFUNDED,
            ),
        )
        .order_by("created_at", "pk")
        .first()
    )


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
    # A locker or a carrier's shop is nobody's address: neighbours share it.
    if order.shipping_kind != ShippingKind.PICKUP_POINT:
        home = _address_key(
            order.country_id, order.zipcode, order.street, order.street_number
        )
        if home is not None and home in _addresses_of(referrer):
            return ReferralRefusal.SAME_ADDRESS
        if home is not None and home in _addresses_of_paid_friends(referrer):
            return ReferralRefusal.FRIENDS_ADDRESS
    # A refund is no refusal (:func:`_first_order`). One that lands meanwhile
    # waits for the friend's lock, and takes the reward back (:func:`take_back`).
    if PaymentLedger.charged_back(order) > 0:
        return ReferralRefusal.ORDER_REFUNDED
    if LoyaltyService.wholesale_blocks_accrual(order):
        return ReferralRefusal.WHOLESALE_ORDER
    return ""


def _home_deliveries() -> QuerySet[Order]:
    """Exclude orders collected from a pickup point. They say nothing
    about where anyone lives."""
    return Order.objects.exclude(shipping_kind=ShippingKind.PICKUP_POINT)


def _addresses_of(referrer: UserAccount) -> set[AddressKey]:
    """Where *referrer* saved an address or had an order brought."""
    return _addresses(UserAddress.objects.filter(user=referrer)) | _addresses(
        _home_deliveries().filter(user=referrer)
    )


def _addresses_of_paid_friends(referrer: UserAccount) -> set[AddressKey]:
    """Where the orders went that already paid for a friend of *referrer*,
    so one household is not a row of new friends. A reward taken back
    counts too. An erased order no longer holds its address."""
    paid = ReferralReward.objects.filter(referral__referrer=referrer).exclude(
        referrer_points=0, friend_points=0
    )
    return _addresses(_home_deliveries().filter(pk__in=paid.values("order_id")))


def _addresses(rows: QuerySet[Any]) -> set[AddressKey]:
    keys = (
        _address_key(*row)
        for row in rows.order_by()
        .values_list("country_id", "zipcode", "street", "street_number")
        .distinct()
    )
    return {key for key in keys if key is not None}


def _address_key(
    country: str | None, zipcode: str, street: str, street_number: str
) -> AddressKey | None:
    """An address as two spellings of it share it: "Ερμού 12", "ΕΡΜΟΥ" with
    the number "12" and "Ermou 12" are one. The flat, the floor and the
    city are left out: each can be written another way without the parcel
    going elsewhere.

    ``None`` without a house number (a dash, a 0, nothing): it names a
    street or a village, not a home. The city would not tell two homes
    apart either: a whole village writes "Χώρα Νάξου", Νάξος, and a rural
    postcode covers several villages.
    """
    split = split_street_line(street)
    number = f"{street_number} {split[1] if split else ''}"
    if not re.search("[1-9]", number):
        return None
    line = unicodedata.normalize("NFC", f"{street} {street_number}")
    latin = unicodedata.normalize("NFKD", greek_to_greeklish(line))
    bare = "".join(char for char in latin if not unicodedata.combining(char))
    return (
        country,
        "".join(zipcode.split()).casefold(),
        frozenset(re.findall(r"\w+", bare.casefold())),
    )
