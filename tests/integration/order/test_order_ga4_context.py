"""``POST /order``'s ``ga4`` object: the shopper's Google Analytics identity.

A valid one is stored on ``order.metadata['ga4']`` (what ``ga4_mp`` reports
the purchase under); a malformed one refuses the order with a 400 and creates
nothing, since a wrong client id would report a visitor who never came; none
stores nothing. It is write-only: no order response carries it back.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from country.factories import CountryFactory
from order.models.order import Order
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories.product import ProductFactory
from region.factories import RegionFactory
from tests.utils.checkout import quoted_body
from tests.utils.legal import shown_legal_documents
from tests.utils.shipping import enable_rate
from user.factories.account import UserAccountFactory

CONTEXT = {
    "clientId": "1234567890.1234567890",
    "sessionId": "1765720000",
    "adUserData": True,
    "adPersonalization": False,
}
STORED = {
    "client_id": "1234567890.1234567890",
    "session_id": "1765720000",
    "ad_user_data": True,
    "ad_personalization": False,
}

pytestmark = [
    pytest.mark.usefixtures("checkout_legal_documents"),
]


@pytest.mark.django_db
@patch(
    "order.checkout.validation.CheckoutValidation.validate_shipping_address",
    return_value=None,
)
@patch(
    "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout",
    return_value={"valid": True, "errors": [], "warnings": []},
)
class TestOrderGa4Context(APITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserAccountFactory()
        self.country = CountryFactory()
        self.region = RegionFactory(country=self.country)
        enable_rate(self.country)
        self.cart = CartFactory(user=self.user)
        CartItemFactory(
            cart=self.cart,
            product=ProductFactory(
                active=True, stock=10, num_images=0, num_reviews=0
            ),
            quantity=1,
        )
        self.pay_way = PayWayFactory(
            provider_code="cod",
            settlement=PaySettlement.COURIER_CASH,
            active=True,
        )
        self.url = reverse("order-list")
        self.client.force_authenticate(user=self.user)

    def _post(self, **extra):
        headers = {"HTTP_X_CART_ID": str(self.cart.uuid)}
        body = {
            "payWayId": self.pay_way.id,
            "termsAccepted": True,
            "legalDocuments": shown_legal_documents(),
            "firstName": "Maria",
            "lastName": "Papadopoulou",
            "email": "maria@example.com",
            "street": "Ermou",
            "streetNumber": "1",
            "city": "Athens",
            "zipcode": "10563",
            "countryId": self.country.alpha_2,
            "regionId": self.region.alpha,
            "phone": "+306900000000",
            **extra,
        }
        return self.client.post(
            self.url,
            quoted_body(self.client, body, **headers),
            format="json",
            **headers,
        )

    def _created(self, response) -> Order:
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return Order.objects.get(id=response.json()["id"])

    def test_a_valid_context_is_stored_as_sent(self, *_mocks):
        response = self._post(ga4=CONTEXT)

        assert self._created(response).metadata["ga4"] == STORED

    def test_a_context_without_a_session_stores_none(self, *_mocks):
        context = {k: v for k, v in CONTEXT.items() if k != "sessionId"}

        response = self._post(ga4=context)

        stored = self._created(response).metadata["ga4"]
        assert stored == {k: v for k, v in STORED.items() if k != "session_id"}

    def test_no_context_stores_nothing(self, *_mocks):
        response = self._post()

        assert "ga4" not in self._created(response).metadata

    def test_an_unknown_key_is_not_stored(self, *_mocks):
        response = self._post(ga4={**CONTEXT, "userId": "42"})

        assert self._created(response).metadata["ga4"] == STORED

    def test_the_order_answer_never_carries_it_back(self, *_mocks):
        response = self._post(ga4=CONTEXT)

        assert "ga4" not in response.json()
        assert "1234567890.1234567890" not in response.content.decode()

    def _refused(self, ga4):
        response = self._post(ga4=ga4)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, (
            response.json()
        )
        assert not Order.objects.exists()
        return response.json()

    def test_a_malformed_client_id_refuses_the_order(self, *_mocks):
        for client_id in (
            "",
            "abc",
            "1234567890",
            "1234567890.",
            ".1234567890",
            "GA1.1.1234567890.1234567890",
            "1234567890.1234567890.1",
            "1234567890.123456789012345678",
            "١٢٣.٤٥٦",  # Arabic-Indic digits: \d would accept them
            " 1234567890.1234567890",  # DRF would trim it into a valid one
            "1234567890.1234567890\n",
        ):
            with self.subTest(client_id=client_id):
                body = self._refused({**CONTEXT, "clientId": client_id})
                assert "clientId" in str(body)

    def test_a_missing_client_id_refuses_the_order(self, *_mocks):
        context = {k: v for k, v in CONTEXT.items() if k != "clientId"}

        assert "clientId" in str(self._refused(context))

    def test_a_malformed_session_id_refuses_the_order(self, *_mocks):
        for session_id in (
            "",
            "abc",
            "0",
            "-1",
            "12 3",
            "1.5",
            "1234567890123456",  # 16 digits
            "٣",  # Arabic-Indic digit
            " 1765720000",  # DRF would trim it into a valid one
            "1765720000 ",
            "1765720000\n",  # Python's $ matches before a trailing newline
        ):
            with self.subTest(session_id=session_id):
                body = self._refused({**CONTEXT, "sessionId": session_id})
                assert "sessionId" in str(body)

    def test_a_non_string_session_id_refuses_the_order(self, *_mocks):
        # RegexField coerces a number to its string; a boolean or a list
        # is not a session id.
        for session_id in ([1765720000], {"id": 1}, None):
            with self.subTest(session_id=session_id):
                self._refused({**CONTEXT, "sessionId": session_id})

    def test_a_missing_or_malformed_consent_refuses_the_order(self, *_mocks):
        for field in ("adUserData", "adPersonalization"):
            without = {k: v for k, v in CONTEXT.items() if k != field}
            with self.subTest(field=field, case="missing"):
                assert field in str(self._refused(without))
            for value in (None, "maybe", [True]):
                with self.subTest(field=field, value=value):
                    assert field in str(
                        self._refused({**CONTEXT, field: value})
                    )

    def test_a_context_that_is_not_an_object_refuses_the_order(self, *_mocks):
        for ga4 in ("1234567890.1234567890", ["x"], None, 7):
            with self.subTest(ga4=ga4):
                self._refused(ga4)
