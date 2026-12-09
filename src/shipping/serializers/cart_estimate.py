"""Serializers for ``GET /api/v1/shipping/cart``.

The cart's "shipping from X" line: what the cheapest delivery of the
cart as it is costs, priced as checkout would price it
(``ShippingService.cart_shipping_from``).
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers


class CartShippingEstimateSerializer(serializers.Serializer):
    """The cheapest delivery of the cart as it is."""

    country_code = serializers.CharField(
        max_length=2,
        help_text=_(
            "The country it was priced for: the store's first shipping "
            "country, the one checkout preselects."
        ),
    )
    price = serializers.DecimalField(
        source="price.amount",
        max_digits=11,
        decimal_places=2,
        help_text=_(
            "The cheapest delivery checkout would charge this cart, after "
            "its free-shipping threshold and free-shipping promotions."
        ),
    )
    currency = serializers.CharField(
        source="price.currency",
        max_length=3,
        help_text=_("Currency of ``price``."),
    )
    free = serializers.BooleanField(
        help_text=_("The cart ships free as it is: ``price`` is 0."),
    )


class CartShippingSerializer(serializers.Serializer):
    """Response payload of the cart shipping endpoint."""

    estimate = CartShippingEstimateSerializer(
        allow_null=True,
        help_text=_(
            "Null when the request names no cart, the cart is empty, the "
            "store ships nowhere, or no delivery it offers can take the "
            "cart."
        ),
    )
