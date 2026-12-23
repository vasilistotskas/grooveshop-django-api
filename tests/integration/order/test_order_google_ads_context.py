"""``POST /order``'s ``google_ads`` object: the click id and ad consent.

A valid one is stored on ``order.metadata['google_ads']`` (what
``google_ads_dm`` reports the purchase with); a malformed one refuses the
order with a 400 and creates nothing, since a wrong click id would credit a
click that never happened; none stores nothing. It is write-only: no order
response carries it back.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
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

GCLID = "Cj0KCQiA-_click_id-123"
CONTEXT = {
    "gclid": GCLID,
    "adUserData": True,
    "adPersonalization": False,
}
STORED = {
    "gclid": GCLID,
    "ad_user_data": True,
    "ad_personalization": False,
}

pytestmark = [
    pytest.mark.usefixtures("checkout_legal_documents"),
]


def _context(order: Order) -> dict:
    """The stored context, without the time the order saved it."""
    context = dict(order.metadata["google_ads"])
    assert datetime.fromisoformat(context.pop("saved_at")) <= timezone.now()
    return context


@pytest.mark.django_db
@patch(
    "order.checkout.validation.CheckoutValidation.validate_shipping_address",
    return_value=None,
)
@patch(
    "order.checkout.validation.CheckoutValidation.validate_cart_for_checkout",
    return_value={"valid": True, "errors": [], "warnings": []},
)
class TestOrderGoogleAdsContext(APITestCase):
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
        response = self._post(googleAds=CONTEXT)

        assert _context(self._created(response)) == STORED

    def test_a_context_without_a_click_id_keeps_the_consent_alone(
        self, *_mocks
    ):
        context = {k: v for k, v in CONTEXT.items() if k != "gclid"}

        response = self._post(googleAds=context)

        assert _context(self._created(response)) == {
            "ad_user_data": True,
            "ad_personalization": False,
        }

    def _stored_with(self, kind: str) -> dict:
        context = {
            **{k: v for k, v in CONTEXT.items() if k != "gclid"},
            kind: GCLID,
        }
        return self._created(self._post(googleAds=context)).metadata[
            "google_ads"
        ]

    def test_a_gbraid_is_stored(self, *_mocks):
        assert self._stored_with("gbraid")["gbraid"] == GCLID

    def test_a_wbraid_is_stored(self, *_mocks):
        assert self._stored_with("wbraid")["wbraid"] == GCLID

    def test_no_context_stores_nothing(self, *_mocks):
        response = self._post()

        assert "google_ads" not in self._created(response).metadata

    def test_an_unknown_key_is_not_stored(self, *_mocks):
        response = self._post(googleAds={**CONTEXT, "email": "x@example.com"})

        assert _context(self._created(response)) == STORED

    def test_the_order_answer_never_carries_it_back(self, *_mocks):
        response = self._post(googleAds=CONTEXT)

        assert "googleAds" not in response.json()
        assert GCLID not in response.content.decode()

    def _refused(self, google_ads):
        response = self._post(googleAds=google_ads)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, (
            response.json()
        )
        assert not Order.objects.exists()
        return response.json()

    def test_a_malformed_click_id_refuses_the_order(self, *_mocks):
        for click_id in (
            "",
            "a b",
            "abc/def",
            "abc.def",
            "a" * 513,
            "\u0661\u0662\u0663",  # Arabic-Indic digits
            " " + GCLID,  # DRF would trim it into a valid one
            GCLID + "\n",  # Python's $ matches before a trailing newline
        ):
            for kind in ("gclid", "gbraid", "wbraid"):
                with self.subTest(kind=kind, click_id=click_id):
                    context = {
                        **{k: v for k, v in CONTEXT.items() if k != "gclid"},
                        kind: click_id,
                    }
                    assert kind in str(self._refused(context))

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
        for value in (GCLID, ["x"], None, 7):
            with self.subTest(value=value):
                self._refused(value)
