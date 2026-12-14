"""One spelling per route: no DRF format-suffix twin (``.json``, ``.api``).

``format_suffix_patterns`` gave every route a second spelling the ingress,
the storefront and the gateway never name. Each app's routing is held to
one spelling here, by one of its list-style routes.
"""

from __future__ import annotations

import pytest
from django.urls import Resolver404, resolve, reverse
from rest_framework import status
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db

ROUTE_PER_APP = [
    pytest.param("b2b:b2b-profile", id="b2b"),
    pytest.param("blog-post-list", id="blog"),
    pytest.param("cart-list", id="cart"),
    pytest.param("country-list", id="country"),
    pytest.param("giftcard:giftcard-check", id="giftcard"),
    pytest.param("loyalty:loyalty-summary", id="loyalty"),
    pytest.param("notifications-by-ids", id="notification"),
    pytest.param("order-list", id="order"),
    pytest.param("payway-list", id="pay_way"),
    pytest.param("product-list", id="product"),
    pytest.param("recommendation-list", id="recommendation"),
    pytest.param("region-list", id="region"),
    pytest.param("search-product", id="search"),
    pytest.param("shipping-acs-station-list", id="shipping_acs"),
    pytest.param("shipping-boxnow-locker-list", id="shipping_boxnow"),
    pytest.param("tag-list", id="tag"),
    pytest.param("user-account-list", id="user"),
]


@pytest.mark.parametrize("route_name", ROUTE_PER_APP)
@pytest.mark.parametrize("suffix", [".json", ".api"])
def test_the_route_has_no_format_suffix_spelling(route_name, suffix):
    path = reverse(route_name)
    resolve(path)

    with pytest.raises(Resolver404):
        resolve(f"{path}{suffix}")

    response = APIClient(HTTP_ACCEPT_LANGUAGE="en").get(f"{path}{suffix}")
    assert response.status_code == status.HTTP_404_NOT_FOUND
