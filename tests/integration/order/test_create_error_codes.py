"""A refused order create carries a stable ``error.type``.

The storefront used to branch on message TEXT — ``detail.includes(
'expired')`` for a lapsed reservation, ``'insufficient stock'`` in the
``cart`` messages — which only ever matched in English, and the
reservation branch could not match at all: the create view answered a
lapsed hold as a generic ``invalid_order_data`` whose ``detail`` never
named it. Now that the API answers in the request's language, text is
not a contract; ``error.type`` is (``OrderCreateErrorType``).
"""

import logging
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import override_settings
from django.urls import reverse
from extra_settings.models import Setting
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from core.cache_backend import STRICT_CACHE_UNAVAILABLE_CODE
from country.factories import CountryFactory
from giftcard import disputes
from giftcard.factories import GiftCardPurchaseFactory
from giftcard.services import GiftCardService
from order.checkout.validation import CheckoutValidation
from order.enum.create_error import OrderCreateErrorType
from order.exceptions import (
    CartNotReadyError,
    InvalidOrderDataError,
    StockReservationError,
)
from order.models.order import Order
from order.views.order.viewset import OrderViewSet
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from region.factories import RegionFactory
from tests.utils.checkout import UNQUOTED, UNQUOTED_DIGEST, quoted_body
from tests.utils.legal import shown_legal_documents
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

    def _post(self, cart, language="en", **unquoted):
        """Order *cart* at its quoted total, or with the *unquoted* fields,
        which the quote refuses too."""
        headers = {
            "HTTP_X_CART_ID": str(cart.uuid),
            "HTTP_X_LANGUAGE": language,
        }
        body = {
            "pay_way_id": self.pay_way.id,
            "terms_accepted": True,
            "legal_documents": shown_legal_documents(language),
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
            **unquoted,
        }
        return self.client.post(
            self.url,
            {
                **body,
                "expected_total": UNQUOTED,
                "expected_cart_digest": UNQUOTED_DIGEST,
            }
            if unquoted
            else quoted_body(self.client, body, **headers),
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

    def test_a_gift_card_on_hold_says_why(self):
        Setting.objects.update_or_create(
            name="GIFT_CARDS_ENABLED",
            defaults={"value_type": Setting.TYPE_BOOL, "value_bool": True},
        )
        purchase = GiftCardPurchaseFactory()
        card = GiftCardService.complete_purchase(purchase)
        assert card is not None
        disputes.open_dispute(purchase, "dp_1")

        response = self._post(self._cart(stock=10), gift_card_codes=[card.code])

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "detail": (
                f"Gift card {card.code} is on hold: the payment that bought "
                "it is disputed with the bank. It can be used again if the "
                "dispute closes in the store's favour."
            ),
            "error": {
                "type": "invalid_gift_card",
                "reason": "gift_card_on_hold",
            },
            "code": "invalid_gift_card",
        }
        assert not Order.objects.exists()

    def test_any_other_cart_problem_is_cart_invalid(self):
        response = self._post(self._cart(stock=10, active=False))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error"]["type"] == (
            OrderCreateErrorType.CART_INVALID
        )
        assert response.json()["code"] == OrderCreateErrorType.CART_INVALID

    @patch(
        "order.checkout.validation.CheckoutValidation.validate_shipping_address"
    )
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

    cart = CartFactory()
    CartItemFactory(cart=cart)
    with patch.object(
        OrderViewSet,
        "_validate_and_create",
        side_effect=RedisConnectionError("down"),
    ):
        response = APIClient().post(
            reverse("order-list"),
            {"legal_documents": shown_legal_documents()},
            format="json",
            HTTP_X_CART_ID=str(cart.uuid),
        )

    assert response.status_code == 503, response.content
    assert response.json()["code"] == STRICT_CACHE_UNAVAILABLE_CODE


def _shipping_address_checkout_fixture():
    user = UserAccountFactory()
    pay_way = PayWayFactory(
        provider_code="cod",
        settlement=PaySettlement.COURIER_CASH,
        active=True,
    )
    country = CountryFactory()
    enable_rate(country)
    region = RegionFactory(country=country)
    cart = CartFactory(user=user)
    product = ProductFactory(num_images=0, num_reviews=0, active=True, stock=10)
    CartItemFactory(cart=cart, product=product, quantity=1)
    body = {
        "pay_way_id": pay_way.id,
        "terms_accepted": True,
        "legal_documents": shown_legal_documents("en"),
        "first_name": "Alice",
        "last_name": "Smith",
        "email": "alice@example.com",
        "street": "Baker St",
        "street_number": "221B",
        "city": "Thessaloniki",
        "zipcode": "54621",
        "country_id": country.alpha_2,
        "region_id": region.alpha,
        "phone": "+306911111111",
    }
    return user, cart, body


@pytest.mark.django_db
def test_address_refused_under_cart_lock_matches_precheck_response(caplog):
    """A carrier or rate switched off between the view's pre-check and
    ``CheckoutService.create_order_from_cart``'s locked re-check answers
    the exact same 400 ``invalid_shipping_address`` body with field
    errors and writes no ERROR log."""
    user, cart, body = _shipping_address_checkout_fixture()
    client = APIClient()
    client.force_authenticate(user=user)
    headers = {"HTTP_X_CART_ID": str(cart.uuid), "HTTP_X_LANGUAGE": "en"}
    payload = quoted_body(client, body, **headers)
    url = reverse("order-list")

    refusal = DjangoValidationError({"zipcode": ["carrier gone"]})
    with patch.object(
        CheckoutValidation,
        "validate_shipping_address",
        side_effect=refusal,
    ):
        precheck_response = client.post(url, payload, format="json", **headers)

    assert precheck_response.status_code == status.HTTP_400_BAD_REQUEST
    expected_body = {
        "zipcode": ["carrier gone"],
        "code": "invalid_shipping_address",
        "fields": {
            "zipcode": [
                {
                    "message": "carrier gone",
                    "code": "invalid_shipping_address",
                }
            ]
        },
    }
    assert precheck_response.json() == expected_body

    caplog.clear()
    with (
        caplog.at_level(logging.ERROR),
        patch.object(
            CheckoutValidation,
            "validate_shipping_address",
            side_effect=[None, refusal],
        ) as mock_validate,
    ):
        locked_response = client.post(url, payload, format="json", **headers)

    assert mock_validate.call_count == 2
    assert locked_response.status_code == status.HTTP_400_BAD_REQUEST
    assert locked_response.json() == expected_body
    assert locked_response.json() == precheck_response.json()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.django_db
def test_agent_checkout_address_refused_under_cart_lock(caplog):
    """An agent checkout request through ``POST /api/v1/order`` gets the
    same 400 ``invalid_shipping_address`` body with field errors and no
    ERROR log when the locked re-check refuses the delivery."""
    gateway_secret = "test-gateway-secret-928"
    _user, cart, body = _shipping_address_checkout_fixture()
    cart.user = None
    cart.save(update_fields=["user"])
    client = APIClient()
    headers = {
        "HTTP_X_CART_ID": str(cart.uuid),
        "HTTP_X_INTERNAL_GATEWAY": gateway_secret,
        "HTTP_X_LANGUAGE": "en",
    }
    agent_body = {
        **body,
        "attribution": {"agentProtocol": "ucp"},
        "agentCheckout": str(uuid4()),
    }
    payload = quoted_body(client, agent_body, **headers)
    url = reverse("order-list")

    refusal = DjangoValidationError({"zipcode": ["carrier gone"]})
    caplog.clear()
    with (
        override_settings(AGENT_GATEWAY_INTERNAL_SECRET=gateway_secret),
        caplog.at_level(logging.ERROR),
        patch.object(
            CheckoutValidation,
            "validate_shipping_address",
            side_effect=[None, refusal],
        ) as mock_validate,
    ):
        response = client.post(url, payload, format="json", **headers)

    assert mock_validate.call_count == 2
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {
        "zipcode": ["carrier gone"],
        "code": "invalid_shipping_address",
        "fields": {
            "zipcode": [
                {
                    "message": "carrier gone",
                    "code": "invalid_shipping_address",
                }
            ]
        },
    }
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
