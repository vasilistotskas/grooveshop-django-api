"""A referral as a store has one: the switches on, two proven accounts."""

from __future__ import annotations

from datetime import timedelta

from allauth.account.models import EmailAddress
from django.utils import timezone

from loyalty import referrals
from loyalty.models import Referral
from order.enum.status import OrderStatus, PaymentStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from tests.utils.store_settings import (
    set_store_setting_int,
    switch_store_settings,
)
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount

REFERRER_POINTS = 50
FRIEND_POINTS = 30


def referrals_on(
    *,
    referrer: int = REFERRER_POINTS,
    friend: int = FRIEND_POINTS,
    max_friends: int = 20,
) -> None:
    switch_store_settings(LOYALTY_ENABLED=True)
    set_store_setting_int("LOYALTY_REFERRAL_REFERRER_POINTS", referrer)
    set_store_setting_int("LOYALTY_REFERRAL_FRIEND_POINTS", friend)
    set_store_setting_int("LOYALTY_REFERRAL_MAX_FRIENDS", max_friends)


def shopper(email: str) -> UserAccount:
    """An account that has proven *email*, with no saved address."""
    made = UserAccountFactory(email=email, num_addresses=0)
    user = UserAccount.objects.get(pk=made.pk)
    EmailAddress.objects.create(
        user=user, email=email, verified=True, primary=True
    )
    return user


def invited(friend: UserAccount, referrer: UserAccount) -> Referral:
    """*friend* signed up with *referrer*'s code, an hour ago."""
    referrals.record_signup(friend, referrals.code_for(referrer))
    referral = Referral.objects.get(friend=friend)
    Referral.objects.filter(pk=referral.pk).update(
        created_at=timezone.now() - timedelta(hours=1)
    )
    referral.refresh_from_db()
    return referral


def order_of(user: UserAccount | None, *, number: str, **values) -> Order:
    """A paid, completed home delivery to Ermou *number*, 10563 Athens."""
    placed = values.pop("created_at", None)
    fields = {
        "email": user.email if user else "guest@example.com",
        "status": OrderStatus.COMPLETED,
        "payment_status": PaymentStatus.COMPLETED,
        "street": "Ερμού",
        "street_number": number,
        "zipcode": "10563",
        "num_order_items": 0,
        **values,
    }
    order = OrderFactory(user=user, **fields)
    if placed is not None:
        Order.objects.filter(pk=order.pk).update(created_at=placed)
    return Order.objects.get(pk=order.pk)
