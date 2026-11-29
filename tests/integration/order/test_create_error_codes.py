"""A refused order create carries a stable ``error.type``.

The storefront used to branch on message TEXT — ``detail.includes(
'expired')`` for a lapsed reservation, ``'insufficient stock'`` in the
``cart`` messages — which only ever matched in English, and the
reservation branch could not match at all: the create view answered a
lapsed hold as a generic ``invalid_order_data`` whose ``detail`` never
named it. Now that the API answers in the request's language, text is
not a contract; ``error.type`` is (``OrderCreateErrorType``).
"""

from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from country.factories import CountryFactory
from order.enum.create_error import OrderCreateErrorType
from order.exceptions import (
    CartNotReadyError,
    InvalidOrderDataError,
    StockReservationError,
)
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from region.factories import RegionFactory
from tests.utils.checkout import quoted_body
from tests.utils.shipping import enable_rate
from user.factories.account import UserAccountFactory

pytestmark = pytest.mark.usefixtures("checkout_legal_documents")


@pytest.mark.django_db
class TestOrderCreateErrorCodes(APITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserAccountFactory()
        self.pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )
        self.country = CountryFactory()
        # Delivered at a rate, so the order the shopper places is quoted.
        enable_rate(self.country)
        self.region = RegionFactory(country=self.country)
        self.url = reverse("order-list")
        self.client.force_authenticate(user=self.user)

    def _post(self, cart, language="en"):
        headers = {
            "HTTP_X_CART_ID": str(cart.uuid),
            "HTTP_X_LANGUAGE": language,
        }
        body = {
            "pay_way_id": self.pay_way.id,
            "terms_accepted": True,
            "first_name": "Alice",
            "last_name": "Smith",
            "email": "alice@example.com",
            "street": "Baker St",
            "street_number": "221B",
            "city": "Thessaloniki",
            "zipcode": "54621",
            "country_id": self.country.alpha_2,
            "region_id": self.region.alpha,
            "phone": "+306911111111",
        }
        return self.client.post(
            self.url,
            quoted_body(self.client, body, **headers),
            format="json",
            **headers,
        )

    def _cart(self, **product):
        cart = CartFactory(user=self.user)
        item_product = ProductFactory(
            num_images=0, num_reviews=0, **{"active": True, **product}
        )
        CartItemFactory(cart=cart, product=item_product, quantity=3)
        return cart

    def test_insufficient_stock_is_a_code_in_every_language(self):
        for language in ("en", "el"):
            with self.subTest(language=language):
                response = self._post(self._cart(stock=1), language)

                assert response.status_code == status.HTTP_400_BAD_REQUEST
                body = response.json()
                assert (
                    body["error"]["type"]
                    == OrderCreateErrorType.INSUFFICIENT_STOCK
                )
                # The per-item messages stay, for display.
                assert body["cart"]

    def test_any_other_cart_problem_is_cart_invalid(self):
        response = self._post(self._cart(stock=10, active=False))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error"]["type"] == (
            OrderCreateErrorType.CART_INVALID
        )
        assert response.json()["code"] == OrderCreateErrorType.CART_INVALID

    @patch("order.checkout.service.CheckoutService.validate_shipping_address")
    @patch("order.checkout.service.CheckoutService.create_order_from_cart")
    def test_a_lapsed_reservation_is_reservation_unavailable(
        self, mock_create, _mock_address
    ):
        mock_create.side_effect = StockReservationError(
            "Reservation 7 has expired"
        )

        response = self._post(self._cart(stock=10))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error"]["type"] == (
            OrderCreateErrorType.RESERVATION_UNAVAILABLE
        )

    def test_a_failed_cart_is_still_invalid_order_data_to_callers(self):
        """Callers that treat a bad cart as invalid order data keep
        working: the typed error is a subclass."""
        error = CartNotReadyError(["x"], insufficient_stock=True)

        assert isinstance(error, InvalidOrderDataError)
        assert "Cart validation failed" in str(error)


@pytest.mark.django_db
def test_a_cache_outage_during_creation_is_the_coded_503():
    """A cache-held bound that fails closed raises ``REDIS_UNAVAILABLE``;
    the view's catch-all must leave it to ``StrictCacheUnavailableMiddleware``
    (a 503 ``temporarily_unavailable``), never answer it as a 500."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from core.cache_backend import STRICT_CACHE_UNAVAILABLE_CODE
    from order.views.order import OrderViewSet

    cart = CartFactory()
    CartItemFactory(cart=cart)
    with patch.object(
        OrderViewSet,
        "_validate_and_create",
        side_effect=RedisConnectionError("down"),
    ):
        response = APIClient().post(
            reverse("order-list"),
            {},
            format="json",
            HTTP_X_CART_ID=str(cart.uuid),
        )

    assert response.status_code == 503, response.content
    assert response.json()["code"] == STRICT_CACHE_UNAVAILABLE_CODE
