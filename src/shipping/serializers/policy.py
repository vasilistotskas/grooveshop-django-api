"""Serializers for ``GET /api/v1/shipping/policy``.

The storefront declares the store's shipping policy once, at
schema.org Organization level (``hasShippingService``), from this
payload. It carries only what the store maintains on its
``ShippingRate`` rows, so nothing in it is a promise the store did not
make.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from shipping.enum import ShippingKind


class ShippingPolicyEntrySerializer(serializers.Serializer):
    """One offer of a (provider, kind) to a country, or to some of its
    regions."""

    country_code = serializers.CharField(
        max_length=2,
        help_text=_("ISO 3166-1 alpha-2 destination country."),
    )
    region_codes = serializers.ListField(
        child=serializers.CharField(),
        help_text=_(
            "The regions of the country this row applies to; empty when "
            "it applies to the whole country. A store that delivers only "
            "to some regions of a country lists them here, and a region "
            "with a lighter weight cap has a row of its own, which "
            "applies there instead of the country's. A region that takes "
            "heavier parcels than the country has no row of its own."
        ),
    )
    excluded_region_codes = serializers.ListField(
        child=serializers.CharField(),
        help_text=_(
            "On a home delivery that applies to the whole country, the "
            "regions of that country it does not reach. Empty on every "
            "other row."
        ),
    )
    pay_way_keys = serializers.ListField(
        child=serializers.CharField(),
        help_text=_(
            "The keys of the active ways to pay that an order delivered by "
            "this row can use, in the order of the payment method list."
        ),
    )
    kind = serializers.ChoiceField(choices=ShippingKind.choices)
    provider_code = serializers.CharField()
    provider_name = serializers.CharField()
    price = serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        help_text=_(
            "The rate's own price for this (provider, zone, kind), "
            "before a free-shipping threshold or a live carrier quote "
            "changes what a particular cart pays."
        ),
    )
    currency = serializers.CharField(
        max_length=3,
        help_text=_("Currency of ``price`` and ``freeShippingThreshold``."),
    )
    free_shipping_threshold = serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        allow_null=True,
        help_text=_(
            "Products subtotal, after discounts and excluding shipping, "
            "from which this combination ships free. Null when it is "
            "never free."
        ),
    )
    delivery_days_min = serializers.IntegerField(
        allow_null=True,
        help_text=_(
            "Fastest delivery in business days after dispatch, or null "
            "when the rate advertises no estimate."
        ),
    )
    delivery_days_max = serializers.IntegerField(
        allow_null=True,
        help_text=_(
            "Slowest delivery in business days after dispatch; null "
            "exactly when ``delivery_days_min`` is."
        ),
    )
    max_weight_grams = serializers.IntegerField(
        allow_null=True,
        help_text=_("Heaviest parcel the rate carries, or null for no cap."),
    )
