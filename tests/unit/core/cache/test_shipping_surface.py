"""The ``shipping`` surface owns the cached shipping reads.

``GET /api/v1/shipping/policy`` is cached by ``cache_methods`` and
answers from the same inputs as checkout, so the surface must purge it
and purge itself when any of them changes.
"""

from __future__ import annotations

from extra_settings.models import Setting

from core.cache.invalidation import surfaces_invalidated_by
from core.cache.registry import expand_with_related, get_surface
from core.utils.views import response_cache_key_prefix
from shipping.cache_surfaces import PRODUCT_SHIPPING_HANDLER
from shipping.views import ProductShippingView, ShippingPolicyView


def test_the_surface_purges_the_cached_policy_response():
    key = response_cache_key_prefix(ShippingPolicyView.__name__, "get")
    patterns = get_surface("shipping").django_patterns

    assert any(
        pattern.strip("*") in key and pattern.startswith("*")
        for pattern in patterns
    )


def test_the_surface_is_stale_when_a_policy_input_changes():
    invalidated_by = get_surface("shipping").invalidated_by

    assert {
        "shipping.ShippingRate",
        "shipping.ShippingProvider",
        "shipping_acs.AcsStation",
    } <= set(invalidated_by)


def test_a_product_or_promotion_edit_purges_the_product_shipping_price():
    """``GET /shipping/product/<id>`` moves with a rate, with the
    product (price, weight, size), with a promotion and with the category
    tree one covers, so each of the four surfaces those edits mark stale
    purges it, Django and Nuxt."""
    key = response_cache_key_prefix(ProductShippingView.__name__, "get")

    for code, model in (
        ("shipping", "shipping.ShippingRate"),
        ("products", "product.Product"),
        ("promotions", "promotion.Promotion"),
        ("categories", "product.ProductCategory"),
    ):
        surface = get_surface(code)
        assert model in surface.invalidated_by
        assert any(
            pattern.strip("*") in key and pattern.startswith("*")
            for pattern in surface.django_patterns
        ), code
        assert any(
            PRODUCT_SHIPPING_HANDLER in pattern
            for pattern in surface.nuxt_patterns
        ), code


def test_a_dispatch_cutoff_edit_purges_the_product_shipping_date():
    """``GET /shipping/product/<id>`` carries a delivery date computed
    from ``DISPATCH_CUTOFF``, an ``extra_settings.Setting`` row: the
    ``settings`` surface such a save marks stale purges ``shipping``
    with it (``related``), Django and Nuxt."""
    key = response_cache_key_prefix(ProductShippingView.__name__, "get")

    purged = [
        get_surface(code)
        for code in expand_with_related(surfaces_invalidated_by(Setting))
    ]

    assert any(
        pattern.strip("*") in key and pattern.startswith("*")
        for surface in purged
        for pattern in surface.django_patterns
    )
    assert any(
        PRODUCT_SHIPPING_HANDLER in pattern
        for surface in purged
        for pattern in surface.nuxt_patterns
    )
