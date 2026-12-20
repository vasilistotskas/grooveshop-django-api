"""``GET /api/v1/shipping/product/<id>`` and
``ShippingService.product_shipping_from``.

The product page's "shipping from X": the cheapest delivery checkout
would charge a cart holding that product alone, to the store's first
shipping country (GR: the only country the shipping migrations seed a
rate for, ``tests/migration_seed.py``), and the day it is expected by.

Dates are chosen against the real calendar: 2026-10-05 is a Monday,
Athens is UTC+3 until Sunday 25 October and UTC+2 after it, and 28
October is a public holiday. The store's cutoff is the declared
default, 15:00.
"""

from __future__ import annotations

import inspect
import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.test import RequestFactory
from django.urls import reverse
from django.utils.cache import get_cache_key, get_max_age
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers
from djmoney.money import Money
from measurement.measures import Distance, Weight
from rest_framework import status
from rest_framework.test import APIClient

from core.utils.views import requires_max_age
from product.factories import ProductFactory
from promotion.enum import BenefitType, PromotionTrigger, TargetScope
from promotion.factories import PromotionFactory
from shipping import views as shipping_views
from shipping.enum import ShippingKind
from shipping.models import ShippingProvider, ShippingRate
from shipping.services import ShippingService
from shipping.views import ProductShippingView
from shipping_acs import config as acs_config
from shipping_acs.services.common import kg_from_grams
from vat.factories import VatFactory

pytestmark = pytest.mark.django_db

BOXNOW_PRICE = Decimal("1.99")
ACS_PRICE = Decimal("2.99")
THRESHOLD = Decimal("39.90")

STORE_SETTINGS = {"PROMOTIONS_ENABLED": True}


@contextmanager
def _store_settings(**overrides):
    values = {**STORE_SETTINGS, **overrides}
    with patch(
        "extra_settings.models.Setting.get",
        side_effect=lambda key, default=None: values.get(key, default),
    ):
        yield


@pytest.fixture(autouse=True)
def _webside_like_store(acs_and_boxnow_configured_tenant, acs_locker_station):
    """GR by BOX NOW locker at 1,99 € and ACS home and pickup at
    2,99 €, all free from 39,90 €, the shape of the first store's
    rates; ``flat_rate`` off."""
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


def _product(price: Decimal = Decimal("10.00"), **fields):
    return ProductFactory(
        stock=10,
        price=Money(price, "EUR"),
        discount_percent=Decimal(0),
        vat=VatFactory(value=0),
        active=True,
        num_images=0,
        num_reviews=0,
        **fields,
    )


def _too_big_for_a_locker(product):
    product.length = Distance(cm=80)
    product.width = Distance(cm=50)
    product.height = Distance(cm=40)
    product.save()
    return product


def _get(product) -> dict:
    response = APIClient().get(
        reverse("shipping-product", kwargs={"product_id": product.pk})
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["estimate"]


def test_an_anonymous_visitor_gets_the_cheapest_delivery():
    estimate = _get(_product())

    assert estimate == {
        "countryCode": "GR",
        "price": 1.99,
        "currency": "EUR",
        "free": False,
        "freeShippingThreshold": 39.9,
        "estimatedDelivery": None,
        "estimatedDeliveryValidUntil": None,
    }


def test_a_product_priced_at_the_threshold_ships_free():
    estimate = _get(_product(THRESHOLD))

    assert estimate["price"] == 0
    assert estimate["free"] is True


def test_the_threshold_is_judged_after_an_automatic_discount():
    """A product listed at 40 € with 10% off every product costs a cart
    36 €: under the threshold, as checkout judges it."""
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.PERCENTAGE,
        benefit_value=Decimal(10),
    )

    estimate = _get(_product(Decimal("40.00")))

    assert estimate["price"] == 1.99
    assert estimate["free"] is False


def test_a_product_too_big_for_a_locker_is_priced_by_the_courier():
    product = _too_big_for_a_locker(_product())

    estimate = _get(product)

    assert estimate["price"] == 2.99


def test_a_product_over_a_rates_weight_cap_skips_that_rate():
    ShippingRate.objects.filter(
        provider__code="boxnow", zone__country_id="GR"
    ).update(max_weight_grams=1000)

    estimate = _get(_product(weight=Weight(g=1500)))

    assert estimate["price"] == 2.99


def test_the_threshold_is_the_lowest_of_the_carriers_that_take_it():
    ShippingRate.objects.filter(
        provider__code="boxnow", zone__country_id="GR"
    ).update(free_shipping_threshold=Decimal("19.90"))
    product = _too_big_for_a_locker(_product())

    estimate = _get(product)

    assert estimate["freeShippingThreshold"] == 39.9


def test_a_product_no_carrier_takes_has_no_estimate():
    ShippingProvider.objects.filter(code="acs").update(is_active=False)
    product = _too_big_for_a_locker(_product())

    assert _get(product) is None


def test_a_store_that_ships_nowhere_has_no_estimate():
    ShippingProvider.objects.update(is_active=False)

    assert _get(_product()) is None


def test_an_automatic_free_shipping_promotion_waives_it():
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FREE_SHIPPING,
    )

    estimate = _get(_product())

    assert estimate["price"] == 0
    assert estimate["free"] is True


def test_a_free_shipping_promotion_for_other_products_does_not():
    promotion = PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FREE_SHIPPING,
        target_scope=TargetScope.PRODUCTS,
    )
    promotion.products.add(_product())

    assert _get(_product())["free"] is False


def test_a_free_shipping_promotion_the_product_alone_misses_does_not():
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FREE_SHIPPING,
        min_subtotal=Money(Decimal("25.00"), "EUR"),
    )

    assert _get(_product())["free"] is False
    assert _get(_product(Decimal("25.00")))["free"] is True


def test_a_free_shipping_code_is_not_applied():
    PromotionFactory(
        trigger=PromotionTrigger.CODE,
        benefit_type=BenefitType.FREE_SHIPPING,
    )

    assert _get(_product())["free"] is False


def test_promotions_switched_off_grant_nothing():
    PromotionFactory(
        trigger=PromotionTrigger.AUTOMATIC,
        benefit_type=BenefitType.FREE_SHIPPING,
    )

    with _store_settings(PROMOTIONS_ENABLED=False):
        assert _get(_product())["free"] is False


def test_a_live_priced_carrier_is_priced_live():
    """ACS priced over ``ACS_Price_Calculation``, as checkout prices it,
    for the parcel's weight bracket."""
    ShippingProvider.objects.filter(code="boxnow").update(is_active=False)
    ShippingRate.objects.filter(
        provider__code="acs",
        zone__country_id="GR",
        kind=ShippingKind.PICKUP_POINT.value,
    ).update(is_active=False)
    product = _product(weight=Weight(g=1500))
    with (
        _store_settings(ACS_DYNAMIC_PRICING_ENABLED=True),
        patch.object(acs_config, "is_configured", return_value=True),
        patch.object(acs_config, "station_origin", return_value="ΑΚ"),
        patch("shipping_acs.client.AcsClient") as client,
    ):
        client.return_value.price_calculation.return_value = {
            "Total_Ammount": 5.21
        }
        cache.clear()
        estimate = _get(product)

    assert estimate["price"] == 5.21
    (payload,), _kwargs = client.return_value.price_calculation.call_args
    assert payload["Weight"] == kg_from_grams(2000)


def test_an_inactive_product_is_not_found():
    product = _product()
    product.active = False
    product.save()

    response = APIClient().get(
        reverse("shipping-product", kwargs={"product_id": product.pk})
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_the_service_answers_what_the_endpoint_serves():
    product = _product()

    estimate = ShippingService.product_shipping_from(product)

    assert estimate is not None
    assert estimate.price == Money(BOXNOW_PRICE, "EUR")
    assert estimate.country_code == "GR"
    assert estimate.free_shipping_threshold == THRESHOLD
    assert estimate.free is False


# --- The estimated delivery date -------------------------------------


def _days(code: str, *, low: int | None, high: int | None) -> None:
    ShippingRate.objects.filter(
        provider__code=code, zone__country_id="GR"
    ).update(delivery_days_min=low, delivery_days_max=high)


@contextmanager
def _at(*args: int):
    """Freeze the clock where the service (the date) and the view (its
    ``max-age``) read it."""
    now = datetime(*args, tzinfo=UTC)
    with (
        patch("shipping.services.timezone.now", return_value=now),
        patch("shipping.views.timezone.now", return_value=now),
    ):
        yield


def _response_at(product, *args: int):
    with _at(*args):
        response = APIClient().get(
            reverse("shipping-product", kwargs={"product_id": product.pk})
        )
    assert response.status_code == status.HTTP_200_OK
    return response


def _dated(product, *args: int) -> dict:
    estimate = _response_at(product, *args).json()["estimate"]
    return {
        key: estimate[key]
        for key in ("estimatedDelivery", "estimatedDeliveryValidUntil")
    }


class TestEstimatedDelivery:
    """The cheapest delivery's rate (BOX NOW here, 1 to 2 business
    days) through ``shipping.delivery``: dispatch at the 15:00 cutoff,
    weekends and Greek public holidays skipped."""

    @pytest.fixture(autouse=True)
    def _rates_with_days(self):
        _days("boxnow", low=1, high=2)
        _days("acs", low=2, high=4)

    def test_before_the_cutoff_it_ships_today(self):
        # Mon 5 Oct 10:00 EEST: dispatch Mon, +2 -> Wed 7.
        assert _dated(_product(), 2026, 10, 5, 7, 0) == {
            "estimatedDelivery": "2026-10-07",
            "estimatedDeliveryValidUntil": "2026-10-05T15:00:00+03:00",
        }

    def test_after_the_cutoff_it_ships_the_next_business_day(self):
        # Mon 5 Oct 15:30 EEST: dispatch Tue, +2 -> Thu 8.
        assert _dated(_product(), 2026, 10, 5, 12, 30) == {
            "estimatedDelivery": "2026-10-08",
            "estimatedDeliveryValidUntil": "2026-10-06T15:00:00+03:00",
        }

    def test_friday_after_the_cutoff_lands_after_the_weekend(self):
        # Fri 9 Oct 16:00 EEST: dispatch Mon 12, +2 -> Wed 14, and the
        # whole weekend gives the same answer.
        assert _dated(_product(), 2026, 10, 9, 13, 0) == {
            "estimatedDelivery": "2026-10-14",
            "estimatedDeliveryValidUntil": "2026-10-12T15:00:00+03:00",
        }

    def test_before_a_greek_holiday_it_skips_the_holiday(self):
        # Tue 27 Oct 16:00 EET: Wed 28 is Ochi Day, dispatch Thu 29,
        # +2 -> Mon 2 Nov.
        assert _dated(_product(), 2026, 10, 27, 14, 0) == {
            "estimatedDelivery": "2026-11-02",
            "estimatedDeliveryValidUntil": "2026-10-29T15:00:00+02:00",
        }

    def test_it_is_the_cheapest_deliverys_own_days(self):
        """Too big for a locker, the product goes by ACS courier at
        2,99 €, and its date is ACS's 4 days, not BOX NOW's 2."""
        product = _too_big_for_a_locker(_product())

        estimate = _response_at(product, 2026, 10, 5, 7, 0).json()["estimate"]

        assert estimate["price"] == 2.99
        assert estimate["estimatedDelivery"] == "2026-10-09"

    def test_a_rate_that_states_no_days_has_no_date(self):
        _days("boxnow", low=None, high=None)

        assert _dated(_product(), 2026, 10, 5, 7, 0) == {
            "estimatedDelivery": None,
            "estimatedDeliveryValidUntil": None,
        }

    def test_an_unreadable_cutoff_keeps_the_price_and_drops_the_date(
        self, caplog
    ):
        """The order path's rule (``store_estimated_delivery``): no date
        is better than one computed from an invented cutoff, and the
        price still shows."""
        product = _product()

        with _store_settings(DISPATCH_CUTOFF="25:99"):
            estimate = _response_at(product, 2026, 10, 5, 7, 0).json()[
                "estimate"
            ]

        assert estimate["price"] == 1.99
        assert estimate["estimatedDelivery"] is None
        assert estimate["estimatedDeliveryValidUntil"] is None
        assert "DISPATCH_CUTOFF setting is not HH:MM: '25:99'" in caplog.text


class TestCachedNoLongerThanTheDateHolds:
    """Django caches the answer for the ``max-age`` it states, and
    that never runs past ``estimatedDeliveryValidUntil``."""

    @pytest.fixture(autouse=True)
    def _rates_with_days(self):
        _days("boxnow", low=1, high=2)

    def test_the_max_age_ends_at_the_cutoff(self):
        # Mon 14:59:30 EEST: 30 seconds before the date moves.
        response = _response_at(_product(), 2026, 10, 5, 11, 59, 30)

        assert get_max_age(response) == 30

    def test_far_from_the_cutoff_it_is_the_catalogue_ttl(self):
        # Mon 05:00 EEST: ten hours left, more than the TTL.
        response = _response_at(_product(), 2026, 10, 5, 2, 0)

        assert get_max_age(response) == settings.DEFAULT_CACHE_TTL

    def test_an_answer_without_a_date_is_the_catalogue_ttl(self):
        _days("boxnow", low=None, high=None)

        response = _response_at(_product(), 2026, 10, 5, 11, 59, 30)

        assert get_max_age(response) == settings.DEFAULT_CACHE_TTL

    def test_the_view_is_cached_for_the_max_age_it_states(self):
        """``cache_methods`` is a no-op under pytest, so this reads the
        decorator off the source, as ``test_cache_methods_vary`` does: a
        fixed timeout would be ``cache_page``'s ``page_timeout``, which
        overrides the response's ``max-age``."""
        source = inspect.getsource(shipping_views)

        assert (
            '@cache_methods(None, methods=["get"])\n'
            "class ProductShippingView(APIView):"
        ) in source


def _cached_view(timeout, prefix):
    """``ProductShippingView`` behind the decorators ``cache_methods``
    stacks (``cache_page`` outside ``vary_on_headers``)."""

    class Probe(ProductShippingView):
        pass

    get = (
        requires_max_age(ProductShippingView.get)
        if timeout is None
        else ProductShippingView.get
    )
    Probe.get = method_decorator(cache_page(timeout, key_prefix=prefix))(
        method_decorator(vary_on_headers("Authorization", "Cookie"))(get)
    )
    return Probe.as_view()


class TestADjangoCopyIsNeverStale:
    """Served through Django's real page cache: a copy made one second
    before the cutoff is gone once the cutoff passes."""

    @pytest.fixture(autouse=True)
    def _rates_with_days(self):
        _days("boxnow", low=1, high=2)

    def _two_requests(self, timeout, prefix):
        cache.clear()
        view = _cached_view(timeout, prefix)
        product = _product()
        request = RequestFactory().get(f"/probe/{product.pk}")

        def serve(*args: int) -> str:
            with _at(*args):
                response = view(request, product_id=product.pk)
                response.render()
            return json.loads(response.content)["estimate"]["estimatedDelivery"]

        # Mon 14:59:59 EEST: dispatch Mon, +2 -> Wed 7.
        before = serve(2026, 10, 5, 11, 59, 59)
        key = get_cache_key(request, key_prefix=prefix)
        assert key is not None
        assert cache.get(key) is not None, "the first answer was not cached"
        # The real clock moves past the entry's one second.
        deadline = time.monotonic() + 5
        while timeout is None and cache.get(key) is not None:
            assert time.monotonic() < deadline, "the copy never expired"
            time.sleep(0.1)
        if timeout is not None:
            time.sleep(1.2)
        # Mon 15:00:01 EEST: dispatch Tue, +2 -> Thu 8.
        after = serve(2026, 10, 5, 12, 0, 1)
        return before, after

    def test_the_copy_expires_at_the_cutoff(self):
        assert self._two_requests(None, "t1078-a") == (
            "2026-10-07",
            "2026-10-08",
        )

    def test_a_fixed_timeout_would_serve_yesterdays_promise(self):
        """The control: with a fixed ``page_timeout`` the entry outlives
        the cutoff, so the assertion above can fail."""
        assert self._two_requests(60, "t1078-b") == (
            "2026-10-07",
            "2026-10-07",
        )
