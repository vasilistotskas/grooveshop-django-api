"""Tracking an order by its number (``POST /api/v1/order/lookup``).

The number is no secret, so the email the order was placed with opens it,
only for an order served as a guest's and for as long as a guest's link
does; a signed-in shopper's cart token opens their own orders instead.
Everything that opens nothing is the same 404, and the answer carries
nothing that reads or acts on the customer.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from knox.models import get_token_model
from rest_framework import status
from rest_framework.test import APIClient

from cart.agent_token import mint_cart_token
from cart.factories import CartFactory
from order.enum.status import OrderStatus
from order.factories.order import OrderFactory
from order.models.order import Order
from order.throttles import OrderLookupThrottle
from order.views.order.viewset import OrderViewSet
from tests.utils.login import signed_in_token
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.django_db

URL = reverse("order-lookup")
AuthToken = get_token_model()


@pytest.fixture(autouse=True)
def _window(settings):
    settings.GUEST_ORDER_ACCESS_DAYS = 14


def _lookup(body: dict, *, cart_token: str | None = None):
    client = APIClient()
    if cart_token is not None:
        client.credentials(HTTP_X_CART_TOKEN=cart_token)
    return client.post(URL, body, format="json")


def _guest_order():
    return OrderFactory(
        user=None,
        email="guest@example.com",
        status=OrderStatus.SHIPPED,
        num_order_items=1,
    )


def _cart_token_for(user) -> str:
    auth_token, _raw = signed_in_token(user)
    cart = CartFactory(user=user, num_cart_items=0)
    return mint_cart_token(cart, auth_token)


class TestByEmail:
    def test_a_guest_order_opens_with_its_number_and_email(self):
        order = _guest_order()

        response = _lookup({"orderId": order.pk, "email": order.email})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data["id"] == order.pk
        assert response.data["status"] == OrderStatus.SHIPPED
        assert len(response.data["items"]) == 1
        assert set(response.data["items"][0]) == {
            "product_name",
            "sku",
            "quantity",
            "total_price",
        }

    def test_it_answers_nothing_that_reads_or_acts_on_the_customer(self):
        """No uuid (it opens the guest's pay and cancel routes), no name,
        address, phone or email."""
        order = _guest_order()

        response = _lookup({"orderId": order.pk, "email": order.email})

        assert set(response.data) == {
            "id",
            "status",
            "status_display",
            "payment_status",
            "payment_status_display",
            "is_paid",
            "created_at",
            "items",
            "pricing_breakdown",
            "tracking_details",
        }

    def test_the_email_is_compared_as_a_mailbox_is(self):
        order = _guest_order()

        response = _lookup({"orderId": order.pk, "email": "Guest@Example.COM"})

        assert response.status_code == status.HTTP_200_OK

    def test_every_miss_is_the_same_404(self):
        order = _guest_order()
        latest = Order.objects.order_by("-pk").first()
        assert latest is not None
        unknown = latest.pk + 1

        wrong_email = _lookup({"orderId": order.pk, "email": "x@example.com"})
        no_order = _lookup({"orderId": unknown, "email": order.email})

        assert wrong_email.status_code == status.HTTP_404_NOT_FOUND
        assert no_order.status_code == status.HTTP_404_NOT_FOUND
        assert wrong_email.json() == no_order.json()

    def test_an_order_past_the_guest_window_does_not_open(self):
        order = _guest_order()
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=15)
        )

        response = _lookup({"orderId": order.pk, "email": order.email})

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_an_account_holders_order_is_read_signed_in(self):
        user = UserAccountFactory(num_addresses=0)
        order = OrderFactory(user=user, email=user.email, num_order_items=0)

        response = _lookup({"orderId": order.pk, "email": user.email})

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_the_email_is_required_without_a_cart_token(self):
        order = _guest_order()

        response = _lookup({"orderId": order.pk})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "email" in response.json()


class TestByCartToken:
    def test_the_owners_token_opens_their_order_without_the_email(self):
        user = UserAccountFactory(num_addresses=0)
        order = OrderFactory(user=user, email=user.email, num_order_items=0)

        response = _lookup(
            {"orderId": order.pk}, cart_token=_cart_token_for(user)
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data["id"] == order.pk

    def test_it_opens_no_one_elses_order(self):
        owner = UserAccountFactory(num_addresses=0)
        order = OrderFactory(user=owner, email=owner.email, num_order_items=0)
        other = UserAccountFactory(num_addresses=0)

        response = _lookup(
            {"orderId": order.pk}, cart_token=_cart_token_for(other)
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_with_the_email_it_also_opens_a_guest_order(self):
        """A shopper's orders from before they signed up are guests'."""
        user = UserAccountFactory(num_addresses=0)
        order = _guest_order()

        response = _lookup(
            {"orderId": order.pk, "email": order.email},
            cart_token=_cart_token_for(user),
        )

        assert response.status_code == status.HTTP_200_OK

    def test_an_unknown_token_is_a_401_never_an_anonymous_lookup(self):
        order = _guest_order()

        response = _lookup(
            {"orderId": order.pk, "email": order.email},
            cart_token="not-a-minted-token",
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestQueries:
    def test_it_reads_the_order_and_its_lines_and_nothing_else(
        self, django_assert_num_queries
    ):
        # The lines' snapshot is all a lookup reads of them: their
        # products, the customer, the history and the invoice stay unread,
        # however many lines the order has.
        order = OrderFactory(
            user=None,
            email="guest@example.com",
            status=OrderStatus.SHIPPED,
            num_order_items=3,
        )

        with django_assert_num_queries(2):
            response = _lookup(
                {"orderId": order.pk, "email": "guest@example.com"}
            )

        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["items"]) == 3


class TestBudget:
    def test_it_has_its_own_fail_closed_budget(self):
        view = OrderViewSet()
        view.action = "lookup"
        throttles = view.get_throttles()

        assert any(isinstance(t, OrderLookupThrottle) for t in throttles)
        assert OrderLookupThrottle.fail_closed is True
        assert (
            "order_lookup"
            in (settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
        )
