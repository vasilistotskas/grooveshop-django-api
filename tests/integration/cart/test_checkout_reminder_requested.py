"""``checkoutReminderRequested`` on the cart: whether its guest ticked the
checkout's box, so a page loaded again knows. It says the same whatever the
store knows about the address.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from cart.checkout_reminder import forget_guest
from cart.factories import CartFactory
from cart.models import Cart, CheckoutVisit
from cart.reminder_switch import REMINDER_EMAIL
from cart.tasks import purge_ended_checkout_visits
from emails import optout
from emails.models import EmailOptOut
from order.factories.order import OrderFactory
from order.tasks.periodic import send_checkout_abandonment_emails
from tests.utils.checkout_reminders import (
    assert_only_the_tick_is_kept,
    left_checkout,
    set_reminder_hours,
    told_of_consent,
)
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

ADDRESS = "guest@example.com"
BOX = reverse("cart-checkout-reminder")


@pytest.fixture(autouse=True)
def _reminding(db):
    switch_store_settings(CART_ENABLED=True, CATALOGUE_ENABLED=True)
    set_reminder_hours(1)


@pytest.fixture
def cart() -> Cart:
    return Cart.objects.create()


def _client(cart: Cart, user=None) -> APIClient:
    client = APIClient(headers={"X-Cart-Id": str(cart.uuid)})
    if user is not None:
        client.force_authenticate(user)
    return client


def _tick(client: APIClient, email: str = ADDRESS) -> None:
    response = client.post(
        BOX,
        {"email": email, "consent": True, "consentText": "Remind me."},
        format="json",
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT


def _requested(client: APIClient) -> bool:
    response = client.get(reverse("cart-detail"))
    assert response.status_code == status.HTTP_200_OK
    assert ADDRESS not in response.content.decode()
    return response.json()["checkoutReminderRequested"]


def test_it_follows_the_box(cart):
    client = _client(cart)
    assert _requested(client) is False

    _tick(client)
    assert _requested(client) is True

    client.delete(BOX)
    assert _requested(client) is False


def test_another_guests_cart_says_nothing_of_it(cart):
    _tick(_client(cart))

    assert _requested(_client(Cart.objects.create())) is False


def test_an_accounts_visit_is_no_request():
    user = UserAccountFactory(num_addresses=0)
    cart = CartFactory(user=user, num_cart_items=0)
    left_checkout(cart)

    assert _requested(_client(cart, user)) is False


def test_a_guests_visit_nobody_ticked_for_is_no_request(cart):
    left_checkout(cart)

    assert _requested(_client(cart)) is False


def test_a_cart_read_without_the_annotation_says_the_same(cart):
    _tick(_client(cart))

    assert Cart.objects.get(pk=cart.pk).checkout_reminder_requested is True
    CheckoutVisit.objects.all().delete()
    assert Cart.objects.get(pk=cart.pk).checkout_reminder_requested is False


@pytest.mark.parametrize("hours", [(), (1,)])
def test_it_costs_the_cart_no_query_of_its_own(cart, hours):
    """The visit is looked up inside the cart's own query, whether or not
    the store sends reminders."""
    set_reminder_hours(*hours)
    client = _client(cart)
    _requested(client)

    with CaptureQueriesContext(connection) as captured:
        _requested(client)

    about_visits = [
        query["sql"]
        for query in captured.captured_queries
        if "cart_checkoutvisit" in query["sql"]
    ]
    assert len(about_visits) == 1
    assert 'FROM "cart_cart"' in about_visits[0]


def _opted_out() -> None:
    # The hash alone: the opt-out's own deletion is tested with the store.
    EmailOptOut.objects.create(
        address_hash=optout.address_hash(ADDRESS),
        type_key=REMINDER_EMAIL,
        source=EmailOptOut.Source.LINK,
    )


def _reminded_in_another_cart() -> None:
    other = Cart.objects.create()
    _tick(_client(other))
    left_checkout(other)
    assert send_checkout_abandonment_emails.run() == 1


@pytest.mark.parametrize("known", [_opted_out, _reminded_in_another_cart])
def test_a_tick_says_nothing_of_the_address(cart, known):
    known()
    client = _client(cart)

    _tick(client)

    assert _requested(client) is True
    client.delete(BOX)
    assert _requested(client) is False


def test_changing_to_an_address_that_gets_none_keeps_the_box_ticked(cart):
    _opted_out()
    client = _client(cart)
    _tick(client, "first@example.com")

    _tick(client)

    assert_only_the_tick_is_kept(cart)
    assert _requested(client) is True


def _opts_out() -> None:
    _opted_out()
    forget_guest(optout.address_hash(ADDRESS))


def _orders_elsewhere() -> None:
    OrderFactory(num_order_items=0, user=None, email=ADDRESS)
    assert send_checkout_abandonment_emails.run() == 0


def _is_reminded_for_the_last_time() -> None:
    told_of_consent(CheckoutVisit.objects.get())
    assert send_checkout_abandonment_emails.run() == 1


@pytest.mark.parametrize(
    "event", [_opts_out, _orders_elsewhere, _is_reminded_for_the_last_time]
)
def test_what_happens_to_the_address_later_does_not_show(cart, event):
    client = _client(cart)
    _tick(client)
    left_checkout(cart)

    event()

    assert not CheckoutVisit.objects.exclude(email="").exists()
    assert _requested(client) is True


@pytest.mark.parametrize("kept", [True, False])
def test_it_ends_with_the_reminders_time_whatever_was_kept(cart, kept):
    if not kept:
        _opted_out()
    client = _client(cart)
    _tick(client)
    CheckoutVisit.objects.update(
        checkout_at=timezone.now() - timedelta(hours=26)
    )

    purge_ended_checkout_visits.run()

    assert _requested(client) is False
