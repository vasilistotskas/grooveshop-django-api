"""``GET /api/v1/shipping/cart`` and ``ShippingService.cart_shipping_from``.

The cart's "shipping from X": the cheapest delivery checkout would charge
the cart as it is, to the store's first shipping country (GR: the only
country the shipping migrations seed a rate for,
``tests/migration_seed.py``).
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from djmoney.money import Money
from rest_framework import status
from rest_framework.test import APIClient

from cart.factories.cart import CartFactory
from cart.factories.item import CartItemFactory
from product.factories import ProductFactory
from promotion.enum import BenefitType, PromotionTrigger
from promotion.factories import PromotionFactory
from shipping.models import ShippingProvider, ShippingRate
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

BOXNOW_PRICE = Decimal("1.99")
ACS_PRICE = Decimal("2.99")
THRESHOLD = Decimal("39.90")


@contextmanager
def _store_settings(**overrides):
    values = {"PROMOTIONS_ENABLED": True, **overrides}
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: values.get(key, default),
    ):
        yield


@pytest.fixture(autouse=True)
def _webside_like_store(acs_and_boxnow_configured_tenant, acs_locker_station):
    """GR by BOX NOW locker at 1,99 € and ACS home and pickup at
    2,99 €, all free from 39,90 €; ``flat_rate`` off."""
    ShippingProvider.objects.filter(code__in=["acs", "boxnow"]).update(
        is_active=True
    )
    ShippingProvider.objects.exclude(code__in=["acs", "boxnow"]).update(
        is_active=False
    )
    for code, price in (("boxnow", BOXNOW_PRICE), ("acs", ACS_PRICE)):
        ShippingRate.objects.filter(
            provider__code=code, zone__country_id="GR"
        ).update(price=price, free_shipping_threshold=THRESHOLD, is_active=True)
    with _store_settings():
        yield


def _cart(*lines: tuple[Decimal, int]):
    cart = CartFactory(user=None)
    for price, quantity in lines:
        product = ProductFactory(
            stock=10,
            price=Money(price, "EUR"),
            discount_percent=Decimal(0),
            vat=VatFactory(value=0),
            active=True,
            num_images=0,
            num_reviews=0,
        )
        CartItemFactory(cart=cart, product=product, quantity=quantity)
    return cart


def _get(**headers):
    response = APIClient().get(reverse("shipping-cart"), **headers)
    assert response.status_code == status.HTTP_200_OK
    return response.json()["estimate"]


def _estimate_for(cart):
    return _get(HTTP_X_CART_ID=str(cart.uuid))


def test_a_cart_under_the_threshold_gets_the_cheapest_delivery():
    assert _estimate_for(_cart((Decimal("10.00"), 2))) == {
        "countryCode": "GR",
        "price": 1.99,
        "currency": "EUR",
        "free": False,
    }


def test_a_cart_that_reaches_the_threshold_ships_free():
    """Two lines that reach 39,90 € only together."""
    estimate = _estimate_for(
        _cart((Decimal("19.95"), 1), (Decimal("19.95"), 1))
    )

    assert estimate["price"] == 0
    assert estimate["free"] is True


def test_the_threshold_is_judged_after_the_carts_discount():
    """40 € with 10% off every product is 36 € to checkout: under it."""
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(10),
    )

    estimate = _estimate_for(_cart((Decimal("40.00"), 1)))

    assert estimate["price"] == 1.99
    assert estimate["free"] is False


def test_a_free_shipping_promotion_waives_it():
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FREE_SHIPPING,
    )

    estimate = _estimate_for(_cart((Decimal("10.00"), 1)))

    assert estimate["free"] is True


def test_an_empty_cart_has_no_estimate():
    assert _estimate_for(_cart()) is None


@pytest.mark.parametrize(
    "headers",
    [{}, {"HTTP_X_CART_ID": str(uuid.uuid4())}],
    ids=["no cart named", "an unknown cart"],
)
def test_a_request_that_names_no_cart_has_no_estimate(headers):
    assert _get(**headers) is None


def test_a_store_that_ships_nowhere_has_no_estimate():
    ShippingProvider.objects.update(is_active=False)

    assert _estimate_for(_cart((Decimal("10.00"), 1))) is None


def test_the_queries_do_not_grow_with_the_carts_lines():
    """The promotions are evaluated over the lines read once with their
    VAT (``Cart.get_items``), so a longer cart costs no query per line."""

    def queries(cart):
        with CaptureQueriesContext(connection) as captured:
            assert _estimate_for(cart) is not None
        return len(captured)

    one_line = queries(_cart((Decimal("5.00"), 1)))
    five_lines = queries(_cart(*[(Decimal("1.00"), 1)] * 5))

    assert five_lines == one_line
