"""What the checkout quote tests share: a one-line cart with a delivery and a
cash-on-delivery fee, the quote and order requests, and the store settings that
switch the features on."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.urls import reverse
from djmoney.money import Money
from rest_framework.test import APIClient

from cart.factories import CartFactory, CartItemFactory
from cart.models import Cart
from country.factories import CountryFactory
from pay_way.enum.settlement import PaySettlement
from pay_way.factories import PayWayFactory
from product.factories import ProductFactory
from tests.utils.checkout import (
    UNQUOTED,
    UNQUOTED_DIGEST,
    quoted_body,
)
from tests.utils.legal import shown_legal_documents
from tests.utils.shipping import enable_rate
from user.factories import UserAccountFactory
from vat.factories import VatFactory

PRICE = Decimal("20.00")


SHIPPING = Decimal("3.00")


FEE = Decimal("2.00")


THRESHOLD = Decimal("50.00")


TOTAL = PRICE + SHIPPING + FEE


QUOTE_PATH = "/api/v1/cart/quote"


STORE_SETTINGS = {
    "PROMOTIONS_ENABLED": True,
    "LOYALTY_ENABLED": True,
    "LOYALTY_REDEMPTION_RATIO_EUR": 100.0,
    "GIFT_CARDS_ENABLED": True,
}


def _store_settings(**overrides):
    values = {**STORE_SETTINGS, **overrides}
    return patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: values.get(key, default),
    )


def _product(price: Decimal = PRICE):
    return ProductFactory(
        stock=10,
        price=Money(price, "EUR"),
        discount_percent=Decimal(0),
        vat=VatFactory(value=0),
        active=True,
        num_images=0,
        num_reviews=0,
    )


def _checkout(price: Decimal = PRICE, *, user=True):
    """One line of ``price``, a 3.00 delivery and a 2.00 cash-on-delivery
    fee, both free from 50.00."""
    owner = UserAccountFactory(num_addresses=0) if user else None
    country = CountryFactory()
    enable_rate(country, price=SHIPPING, free_shipping_threshold=THRESHOLD)
    # ``CartFactory`` gets-or-creates on the user, so a second guest
    # cart would be the first one again.
    cart = CartFactory(user=owner) if owner else Cart.objects.create()
    cart.items.all().delete()
    product = _product(price)
    CartItemFactory(cart=cart, product=product, quantity=1)
    pay_way = PayWayFactory(
        settlement=PaySettlement.COURIER_CASH,
        active=True,
        cost=Money(FEE, "EUR"),
        free_threshold=Money(THRESHOLD, "EUR"),
    )
    client = APIClient()
    if owner is not None:
        client.force_authenticate(user=owner)
    return SimpleNamespace(
        user=owner,
        cart=cart,
        product=product,
        pay_way=pay_way,
        country=country,
        client=client,
    )


def _post_quote(checkout, client=None, **body):
    return (client or checkout.client).post(
        reverse("cart-quote"),
        body,
        format="json",
        HTTP_X_CART_ID=str(checkout.cart.uuid),
    )


def _choices(checkout) -> dict:
    return {
        "pay_way_id": checkout.pay_way.id,
        "shipping_kind": "home_delivery",
        "country_id": checkout.country.alpha_2,
        "email": "eleni@example.com",
    }


def _quote(checkout, **body) -> dict:
    response = _post_quote(checkout, **body)
    assert response.status_code == 200, response.content
    return response.json()


def _address(checkout) -> dict:
    return {
        "first_name": "Eleni",
        "last_name": "Georgiou",
        "email": "eleni@example.com",
        "street": "Akadimias",
        "street_number": "3",
        "city": "Athens",
        "zipcode": "10671",
        "country_id": checkout.country.alpha_2,
        "phone": "+306900000002",
        "shipping_kind": "home_delivery",
    }


def _post_order(
    checkout, *, expected_total=None, expected_cart_digest=None, **extra
):
    """Place the order, at ``expected_total`` and ``expected_cart_digest``
    or else at its own quote's. A total of its own is sent with the digest
    given, or one no quote gave."""
    body = {
        **_address(checkout),
        "pay_way_id": checkout.pay_way.id,
        "terms_accepted": True,
        "legal_documents": shown_legal_documents(),
        **extra,
    }
    headers = {"HTTP_X_CART_ID": str(checkout.cart.uuid)}
    if expected_total is None:
        body = quoted_body(checkout.client, body, **headers)
    else:
        body["expected_total"] = expected_total
        body["expected_cart_digest"] = expected_cart_digest or UNQUOTED_DIGEST
    return checkout.client.post(
        reverse("order-list"), body, format="json", **headers
    )


def _guards(quote: dict | None) -> dict:
    """What a client sends back of a quote: its total and its cart. The
    pair of a shape only when the quote was refused, which no order is
    placed at."""
    if quote is None:
        return {
            "expected_total": UNQUOTED,
            "expected_cart_digest": UNQUOTED_DIGEST,
        }
    return {
        "expected_total": quote["expectedTotal"],
        "expected_cart_digest": quote["cartDigest"],
    }


def _money(value) -> Decimal:
    return Decimal(str(value))
