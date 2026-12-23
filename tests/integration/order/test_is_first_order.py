"""``Order.is_first_order`` — the Google Ads ``new_customer`` signal.

Google asks for the parameter to be calculated, not hardcoded; a wrong
value skews new-customer acquisition reporting for every campaign that
optimises on it. An account's order counts the account and, once its own
address is verified, that address's guest orders, so a guest who later
registers stays one customer. A guest's order counts guest orders only, and
a typed address never brings in history: whoever places an order reads the
flag.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from allauth.account.models import EmailAddress
from django.utils import timezone

from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models import Order
from user.factories.account import UserAccountFactory


def _backdate(order: Order, days: int) -> None:
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(days=days)
    )
    order.refresh_from_db()


@pytest.fixture(autouse=True)
def _in_a_store(bind_tenant_and_schema) -> None:
    # Verified addresses are per store: ``public`` has none.
    bind_tenant_and_schema(SimpleNamespace(schema_name="a_store"))


def _account(address: str, *, verified: bool):
    user = UserAccountFactory(email=address)
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email=address, verified=verified, primary=True
    )
    return user


def _earlier(**kwargs) -> Order:
    """A prior order that COUNTS.

    The factory picks a random status, and a canceled one is excluded
    by design — which made this suite pass or fail on the draw (CI
    shard 1, 2026-09-17). Pinned to a status that counts.
    """
    order = cast(
        Order,
        OrderFactory(num_order_items=0, status=OrderStatus.PENDING, **kwargs),
    )
    _backdate(order, days=3)
    return order


@pytest.mark.django_db
class TestIsFirstOrder:
    def test_the_only_order_is_the_first(self) -> None:
        order = OrderFactory(num_order_items=0)

        assert order.is_first_order is True

    def test_an_earlier_order_by_the_same_account_makes_it_a_repeat(
        self,
    ) -> None:
        user = UserAccountFactory()
        earlier = _earlier(user=user)
        later = OrderFactory(num_order_items=0, user=user)

        assert later.is_first_order is False
        assert earlier.is_first_order is True

    def test_a_canceled_earlier_order_does_not_count(self) -> None:
        # A checkout that never completed is not a prior purchase.
        user = UserAccountFactory()
        canceled = OrderFactory(
            num_order_items=0, user=user, status=OrderStatus.CANCELED
        )
        _backdate(canceled, days=3)
        later = OrderFactory(num_order_items=0, user=user)

        assert later.is_first_order is True

    def test_guests_are_matched_by_email_case_insensitively(self) -> None:
        _earlier(user=None, email="Repeat@Example.com")
        later = OrderFactory(
            num_order_items=0, user=None, email="repeat@example.com"
        )

        assert later.is_first_order is False

    def test_a_different_guest_email_is_a_first_order(self) -> None:
        _earlier(user=None, email="one@example.com")
        later = OrderFactory(
            num_order_items=0, user=None, email="two@example.com"
        )

        assert later.is_first_order is True

    def test_another_accounts_order_does_not_count(self) -> None:
        _earlier(user=UserAccountFactory())
        later = OrderFactory(num_order_items=0, user=UserAccountFactory())

        assert later.is_first_order is True

    def test_an_accounts_order_counts_the_guest_orders_of_its_own_address(
        self,
    ) -> None:
        user = _account("owner@example.com", verified=True)
        _earlier(user=None, email="Owner@Example.com")
        later = OrderFactory(
            num_order_items=0, user=user, email="work@example.com"
        )

        assert later.is_first_order is False

    def test_an_unverified_address_brings_no_guest_orders(self) -> None:
        # Anyone can sign up with an address that is not theirs.
        user = _account("owner@example.com", verified=False)
        _earlier(user=None, email="owner@example.com")
        later = OrderFactory(
            num_order_items=0, user=user, email="owner@example.com"
        )

        assert later.is_first_order is True

    def test_a_typed_address_brings_no_guest_orders(self) -> None:
        # Someone else's address on the order says nothing of its history.
        user = _account("owner@example.com", verified=True)
        _earlier(user=None, email="someone@example.com")
        later = OrderFactory(
            num_order_items=0, user=user, email="someone@example.com"
        )

        assert later.is_first_order is True

    def test_a_guests_order_says_nothing_of_the_account_with_its_address(
        self,
    ) -> None:
        # The guest reads the flag: ``False`` here would tell whoever typed
        # the address that somebody's account ordered with it.
        account = _account("owner@example.com", verified=True)
        _earlier(user=account, email="owner@example.com")
        later = OrderFactory(
            num_order_items=0, user=None, email="owner@example.com"
        )

        assert later.is_first_order is True
