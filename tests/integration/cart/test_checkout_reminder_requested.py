"""``checkoutReminderRequested`` on the cart: whether a guest's consent to be
reminded stands for it, so a page loaded again knows the box was ticked.
"""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories import CartFactory
from cart.models import Cart, CheckoutVisit
from tests.utils.checkout_reminders import left_checkout, set_reminder_hours
from tests.utils.store_settings import switch_store_settings
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

ADDRESS = "guest@example.com"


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


def _tick(client: APIClient) -> None:
    response = client.post(
        "/api/v1/cart/checkout-reminder",
        {"email": ADDRESS, "consent": True, "consentText": "Remind me."},
        format="json",
    )
    assert response.status_code == status.HTTP_204_NO_CONTENT


def _requested(client: APIClient) -> bool:
    response = client.get("/api/v1/cart")
    assert response.status_code == status.HTTP_200_OK
    assert ADDRESS not in response.content.decode()
    return response.json()["checkoutReminderRequested"]


def test_it_follows_the_box(cart):
    client = _client(cart)
    assert _requested(client) is False

    _tick(client)
    assert _requested(client) is True

    client.delete("/api/v1/cart/checkout-reminder")
    assert _requested(client) is False


def test_another_guests_cart_says_nothing_of_it(cart):
    _tick(_client(cart))

    assert _requested(_client(Cart.objects.create())) is False


def test_an_accounts_visit_is_no_request():
    user = UserAccountFactory(num_addresses=0)
    cart = CartFactory(user=user, num_cart_items=0)
    left_checkout(cart)

    assert _requested(_client(cart, user)) is False


def test_a_guests_visit_without_an_address_is_no_request(cart):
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
