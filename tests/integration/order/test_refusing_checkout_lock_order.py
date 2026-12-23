"""A signed-in buyer's refusal of marketing email holds for the address their
account has when the order is placed, read under the account's row lock.

Every writer takes the cart, the account, the orders and last the opt-outs
(``docs/order/creation.md``). Real commits on real connections: each test puts
another writer of the same rows between the checkout's steps and asserts who
waited for whom, that nobody failed, and the exact refusals left.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection, transaction
from django_tenants.utils import schema_context

from cart.models.cart import Cart
from emails import optout
from emails.models import MARKETING_WITHOUT_CONSENT, EmailOptOut
from order.checkout.service import CheckoutService
from order.guest_claim import claim_guest_orders
from order.models.history import OrderHistory
from order.models.order import Order
from tests.utils.concurrency import Worker, in_thread
from tests.utils.guest_checkout import GuestCheckout
from user.adapter import SocialAccountAdapter
from user.factories.account import UserAccountFactory
from user.models.account import UserAccount
from user.services.gdpr import anonymise_and_delete_user
from user.services.subscription import lock_account

pytestmark = pytest.mark.django_db(transaction=True)

#: Seconds a call on its own connection has to wait for a lock, or to end.
WAIT = 20
SHIPPED_TO = "maria@example.com"  # ``GuestCheckout.address``
ACCOUNT = "account@example.com"
CHANGED = "changed@example.com"


@pytest.fixture
def buyer():
    return UserAccountFactory(email=ACCOUNT, num_addresses=0)


@pytest.fixture(params=["a new order", "a resumed guest order"])
def checkout(request):
    made = GuestCheckout()
    if request.param == "a resumed guest order":
        made.order()
    return made


def refused() -> set[str]:
    """The addresses the checkout's refusal holds for, of those in play."""
    hashes = set(
        EmailOptOut.objects.filter(
            type_key=MARKETING_WITHOUT_CONSENT,
            source=EmailOptOut.Source.CHECKOUT,
        ).values_list("address_hash", flat=True)
    )
    return {
        address
        for address in (SHIPPED_TO, ACCOUNT, CHANGED)
        if optout.address_hash(address) in hashes
    }


def refuse(checkout: GuestCheckout, buyer: UserAccount) -> Order:
    return checkout.order(extra={"user": buyer, "marketing_opt_out": True})


class Beside:
    """Calls on connections of their own, and what they raised."""

    def __init__(self) -> None:
        self.failures: list[BaseException] = []
        self._schema = connection.schema_name

    def start(self, call: Callable[[], object]) -> Worker:
        def run() -> None:
            with schema_context(self._schema):
                call()

        return in_thread(run, self.failures)


@pytest.fixture
def beside():
    return Beside()


def test_the_address_is_the_one_the_account_has_by_then(
    checkout, buyer, beside
):
    with transaction.atomic():
        UserAccount.objects.filter(pk=buyer.pk).update(email=CHANGED)
        ordering = beside.start(lambda: refuse(checkout, buyer))
        waited = ordering.blocked_within(WAIT)
    ordering.finish(WAIT)

    assert beside.failures == []
    assert waited
    assert refused() == {SHIPPED_TO, CHANGED}


def test_an_account_deleted_meanwhile_refuses_nothing(buyer, beside):
    checkout = GuestCheckout()
    placed = checkout.order()
    answered: list[int] = []
    with transaction.atomic():
        UserAccount.objects.get(pk=buyer.pk).delete()
        ordering = beside.start(
            lambda: answered.append(refuse(checkout, buyer).pk)
        )
        waited = ordering.blocked_within(WAIT)
    ordering.finish(WAIT)

    assert beside.failures == []
    assert waited
    assert answered == [placed.pk]
    assert refused() == {SHIPPED_TO}


def test_an_address_proven_meanwhile_claims_the_order_first(buyer, beside):
    """The proof holds the account, then takes its guest orders: the very one
    the checkout resumes."""
    checkout = GuestCheckout()
    placed = checkout.order()
    with transaction.atomic():
        UserAccount.objects.filter(pk=buyer.pk).update(email=SHIPPED_TO)
        ordering = beside.start(lambda: refuse(checkout, buyer))
        waited = ordering.blocked_within(WAIT)
        claimed = claim_guest_orders(buyer, SHIPPED_TO)
    ordering.finish(WAIT)

    assert beside.failures == []
    assert waited
    assert claimed == 1
    placed.refresh_from_db()
    assert placed.user_id == buyer.pk
    assert Order.objects.count() == 1
    assert refused() == {SHIPPED_TO}


def test_an_erasure_begun_meanwhile_waits_and_erases_the_order(buyer, beside):
    """It takes the cart, the account and the orders, as the checkout does."""
    checkout = GuestCheckout()
    Cart.objects.filter(pk=checkout.cart.pk).update(user=buyer)
    begun: list[Worker] = []
    waited: list[bool] = []

    def erase_then_lock(account_pk: int) -> UserAccount | None:
        """The checkout holds the cart alone when the erasure begins."""
        begun.append(
            beside.start(
                lambda: anonymise_and_delete_user(
                    UserAccount.objects.get(pk=account_pk)
                )
            )
        )
        waited.append(begun[0].blocked_within(WAIT))
        return lock_account(account_pk)

    with patch(
        "order.checkout.service.lock_account", side_effect=erase_then_lock
    ):
        placed = refuse(checkout, buyer)
    begun[0].finish(WAIT)

    assert beside.failures == []
    assert waited == [True]
    placed.refresh_from_db()
    assert placed.user_id is None
    assert placed.email.endswith("@deleted.invalid")
    assert not UserAccount.objects.filter(pk=buyer.pk).exists()


def sign_up_through_google(rf) -> None:
    """A new account of the buyer's own address, which refuses in the
    header: the provider vouches for the address, so the account takes its
    guest orders."""
    request = rf.post("/", headers={"X-Marketing-Opt-Out": "1"})
    SessionMiddleware(lambda _: None).process_request(request)
    SocialAccountAdapter(request).save_user(
        request,
        SocialLogin(
            user=UserAccount(email=SHIPPED_TO),
            account=SocialAccount(provider="google", uid="google-user-1"),
            email_addresses=[
                EmailAddress(email=SHIPPED_TO, verified=True, primary=True)
            ],
        ),
    )


def test_a_provider_sign_up_meanwhile_waits_for_the_guests_order(beside, rf):
    """The guest's repeat holds the order and then refuses; the sign-up takes
    the guest's orders before it refuses, so it holds nothing the repeat
    asks for."""
    checkout = GuestCheckout()
    placed = checkout.order()
    refuse_marketing = CheckoutService._refuse_marketing
    signing_up: list[Worker] = []
    waited: list[bool] = []

    def sign_up_then_refuse(order, **kwargs) -> None:
        signing_up.append(beside.start(lambda: sign_up_through_google(rf)))
        waited.append(signing_up[0].blocked_within(WAIT))
        refuse_marketing(order, **kwargs)

    with patch.object(
        CheckoutService, "_refuse_marketing", side_effect=sign_up_then_refuse
    ):
        repeated = checkout.order(extra={"marketing_opt_out": True})
    signing_up[0].finish(WAIT)

    assert beside.failures == []
    assert waited == [True]
    assert repeated.pk == placed.pk
    account = UserAccount.objects.get(email=SHIPPED_TO)
    placed.refresh_from_db()
    assert placed.user_id == account.pk
    assert placed.recorded_marketing_refusal is True
    assert account.recorded_marketing_refusal is True
    assert refused() == {SHIPPED_TO}


def test_whoever_holds_the_order_can_still_refer_to_the_account(buyer, beside):
    """A line of the order's history by its buyer: its foreign key to the
    account is checked at the commit, while the checkout holds the account and
    waits for the order."""
    checkout = GuestCheckout()
    placed = checkout.order()
    with transaction.atomic():
        Order.objects.select_for_update().get(pk=placed.pk)
        ordering = beside.start(lambda: refuse(checkout, buyer))
        waited = ordering.blocked_within(WAIT)
        OrderHistory.objects.create(
            order=placed, user=buyer, change_type="NOTE", description="Rang"
        )
    ordering.finish(WAIT)

    assert beside.failures == []
    assert waited
    assert refused() == {SHIPPED_TO, ACCOUNT}
