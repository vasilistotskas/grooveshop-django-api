"""The total and cart an order is created at, asked for the way a client asks.

Order creation requires ``expectedTotal`` (the amount due the client
showed the buyer) and ``expectedCartDigest`` (the cart it priced), as
``POST /cart/quote`` returned them. A test that creates an order quotes
it first, with the same inputs, and sends both back, as the storefront
and the agent gateway do. A test of a refusal (``total_changed``,
``cart_changed``) sends another on purpose.
"""

from __future__ import annotations

from typing import Any

from django.urls import reverse

from b2b.services import B2BPricingService
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import ShippingChoice
from shipping.enum import ShippingKind

# The total sent with an order its quote refuses too (a pay way not on
# offer, a gift card guess, points the order cannot take, a body the
# serializer refuses): there is no quoted total to send, and creation
# refuses the order before it compares one.
UNQUOTED = {"amount": 0, "currency": "EUR"}
UNQUOTED_DIGEST = "unquoted"


def _quote(
    cart,
    shipping_address: dict[str, Any],
    *,
    pay_way,
    user=None,
    loyalty_points_to_redeem: int | None = None,
    gift_card_codes: list[str] | None = None,
):
    """The quote of the order ``CheckoutService.create_order_from_cart``
    creates from these arguments, priced as creation prices it (the cart's
    wholesale prices bound first)."""
    B2BPricingService.bind_cart(cart, user)
    quote = OrderQuoteService.quote(
        cart,
        user=user,
        email=shipping_address.get("email") or "",
        pay_way=pay_way,
        shipping=ShippingChoice.of(shipping_address),
        loyalty_points=loyalty_points_to_redeem,
        gift_card_codes=gift_card_codes,
    )
    assert quote.expected_total is not None, "the order is not priced"
    return quote


def quoted_body(client, body: dict[str, Any], **request) -> dict[str, Any]:
    """``body`` for ``POST /api/v1/order`` with the ``expectedTotal`` its
    quote returns: ``body`` posted to ``POST /cart/quote`` by the same
    client with the same ``request`` arguments (headers, ``format``).

    Order creation takes a body without a delivery kind as a home
    delivery (``ShippingQuote.delivery_kind``) while the quote prices
    no delivery without one, so the quote is asked with that kind."""
    request.setdefault("format", "json")
    has_kind = "shippingKind" in body or "shipping_kind" in body
    quoted = {
        **body,
        **({} if has_kind else {"shippingKind": ShippingKind.HOME_DELIVERY}),
    }
    response = client.post(reverse("cart-quote"), quoted, **request)
    assert response.status_code == 200, response.json()
    quote = response.json()
    assert quote["expectedTotal"] is not None, "the order is not priced"
    return {
        **body,
        "expectedTotal": quote["expectedTotal"],
        "expectedCartDigest": quote["cartDigest"],
    }


def priced(**creation) -> dict[str, Any]:
    """The arguments of ``CheckoutService.create_order_from_cart`` with the
    ``expected_total`` and ``expected_cart_digest`` a client would send for
    them (``_quote``). The digest is compared before the total, so an order
    that names a total of its own is refused as ``cart_changed`` unless it
    names its digest too."""
    if "expected_total" in creation:
        return {"expected_cart_digest": UNQUOTED_DIGEST, **creation}
    quote = _quote(
        creation["cart"],
        creation["shipping_address"],
        pay_way=creation["pay_way"],
        user=creation.get("user"),
        loyalty_points_to_redeem=creation.get("loyalty_points_to_redeem"),
        gift_card_codes=creation.get("gift_card_codes"),
    )
    return {
        "expected_total": quote.expected_total,
        "expected_cart_digest": quote.cart_digest,
        **creation,
    }
