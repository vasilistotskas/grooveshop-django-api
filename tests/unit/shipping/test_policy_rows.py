"""What each row of the shipping policy says beyond its rate: the ways to
pay, the regions a home delivery does not reach, and a region that carries
less."""

from __future__ import annotations

from decimal import Decimal
from unittest import mock
from unittest.mock import patch

import pytest

from core.cache.invalidation import surfaces_invalidated_by
from core.cache.registry import expand_with_related
from country.factories import CountryFactory
from pay_way import tasks as pay_way_tasks
from pay_way.factories import PayWayFactory, PayWayShippingExclusionFactory
from pay_way.models import PayWay, PayWayShippingExclusion
from pay_way.services import PayWayService
from region.factories import RegionFactory
from shipping.enum import ShippingKind
from shipping.factories import (
    ShippingProviderFactory,
    ShippingRateFactory,
    ShippingZoneFactory,
)
from shipping.models import ShippingProvider
from shipping.policy import ShippingPolicy
from tenant.credentials import PAYMENT_CREDENTIAL_FIELDS
from tests.utils.shipping import enable_rate, registered_carrier
from tests.utils.staff import store_tenant

pytestmark = pytest.mark.django_db

LOCKERS = "rows_lockers"


@pytest.fixture(autouse=True)
def _no_other_carrier():
    ShippingProvider.objects.exclude(code="flat_rate").update(is_active=False)
    ShippingProvider.objects.filter(code="flat_rate").update(is_active=True)
    PayWay.objects.update(active=False)


@pytest.fixture
def lockers():
    provider = ShippingProviderFactory(
        code=LOCKERS,
        supports_home_delivery=False,
        supports_pickup_point=True,
        priority=2,
    )
    with registered_carrier(LOCKERS):
        yield provider


def _rows(country, *names):
    return [
        {name: row[name] for name in names}
        for row in ShippingPolicy.shipping_policy()
        if row["country_code"] == country.alpha_2
    ]


@pytest.fixture
def chargeable_providers():
    with patch.object(
        PayWayService, "is_provider_configured", return_value=True
    ):
        yield


def test_each_row_lists_the_ways_to_pay_its_delivery_can_use(
    lockers, chargeable_providers
):
    """A store that ships lockers and home to one country and lockers up to
    4 kg to another, where only a card is taken."""
    greece = CountryFactory(alpha_2="GR", num_regions=0)
    cyprus = CountryFactory(alpha_2="CY", num_regions=0)
    enable_rate(greece)
    for country, cap in ((greece, None), (cyprus, 4000)):
        enable_rate(
            country,
            provider_code=LOCKERS,
            kind=ShippingKind.PICKUP_POINT,
            max_weight_grams=cap,
        )
    cash = PayWayFactory.create_offline_payment(
        key="CASH_ON_DELIVERY", active=True, sort_order=1
    )
    PayWayFactory.create_online_payment(
        key="CREDIT_CARD", active=True, sort_order=2
    )
    PayWayShippingExclusionFactory(
        pay_way=cash,
        shipping_provider=lockers,
        shipping_kind=ShippingKind.PICKUP_POINT.value,
        country=cyprus,
    )

    rows = {
        (row["country_code"], row["kind"]): (
            row["max_weight_grams"],
            row["pay_way_keys"],
        )
        for row in ShippingPolicy.shipping_policy()
    }

    both = ["CASH_ON_DELIVERY", "CREDIT_CARD"]
    assert rows == {
        ("GR", "home_delivery"): (None, both),
        ("GR", "pickup_point"): (None, both),
        ("CY", "pickup_point"): (4000, ["CREDIT_CARD"]),
    }


def test_a_way_the_store_cannot_charge_is_not_listed():
    country = CountryFactory(num_regions=0)
    enable_rate(country)
    PayWayFactory.create_offline_payment(
        key="CASH_ON_DELIVERY", active=True, sort_order=1
    )
    PayWayFactory.create_online_payment(
        key="CREDIT_CARD", active=True, sort_order=2
    )

    assert _rows(country, "pay_way_keys") == [
        {"pay_way_keys": ["CASH_ON_DELIVERY"]}
    ]


def test_a_home_row_lists_only_what_every_home_carrier_takes():
    """A home delivery names no carrier at checkout, so what one home
    carrier excludes is not offered for any."""
    country = CountryFactory(num_regions=0)
    enable_rate(country)
    other = ShippingProviderFactory(code="rows_second", priority=3)
    cash = PayWayFactory.create_offline_payment(
        key="CASH_ON_DELIVERY", active=True, sort_order=1
    )
    PayWayFactory.create_offline_payment(
        key="BANK_TRANSFER", active=True, sort_order=2
    )
    # The same key twice is listed once.
    PayWayFactory.create_offline_payment(
        key="BANK_TRANSFER", active=True, sort_order=3
    )
    PayWayShippingExclusionFactory(
        pay_way=cash,
        shipping_provider=ShippingProvider.objects.get(code="flat_rate"),
        shipping_kind=ShippingKind.HOME_DELIVERY.value,
    )

    with registered_carrier(other.code):
        enable_rate(country, provider_code=other.code)
        rows = _rows(country, "provider_code", "pay_way_keys")

    assert {row["provider_code"]: row["pay_way_keys"] for row in rows} == {
        "flat_rate": ["BANK_TRANSFER"],
        other.code: ["BANK_TRANSFER"],
    }


@pytest.mark.parametrize("field", PAYMENT_CREDENTIAL_FIELDS)
def test_a_payment_credential_change_queues_the_purge(field):
    tenant = store_tenant("payment_shop")

    with mock.patch("tenant.switches.dispatch_on_commit") as dispatch:
        setattr(tenant, field, "changed-value")
        tenant.save()

    assert dispatch.call_args_list == [
        mock.call(
            pay_way_tasks.purge_payment_gate_surfaces,
            schema_name="payment_shop",
        )
    ]


def test_the_purge_marks_the_pay_ways_and_the_shipping_policy():
    with mock.patch.object(pay_way_tasks, "mark_model_stale") as mark:
        pay_way_tasks.purge_payment_gate_surfaces.run()

    assert mark.call_args_list == [mock.call(PayWay)]
    assert "shipping" in expand_with_related(surfaces_invalidated_by(PayWay))


def test_the_home_row_names_the_regions_it_does_not_reach(lockers):
    country = CountryFactory(num_regions=0)
    RegionFactory(country=country)
    crete = RegionFactory(country=country)
    enable_rate(country)
    enable_rate(country, provider_code=LOCKERS, kind=ShippingKind.PICKUP_POINT)
    ShippingZoneFactory(country=country, regions=[crete])

    rows = _rows(country, "kind", "region_codes", "excluded_region_codes")

    assert sorted(rows, key=lambda row: row["kind"]) == [
        {
            "kind": "home_delivery",
            "region_codes": [],
            "excluded_region_codes": [crete.alpha],
        },
        {
            "kind": "pickup_point",
            "region_codes": [],
            "excluded_region_codes": [],
        },
    ]


@pytest.mark.parametrize(
    ("base_cap", "region_cap", "region_row"),
    [
        (20000, 5000, True),
        (None, 5000, True),
        (20000, 20000, False),
        (20000, 30000, False),
        (20000, None, False),
    ],
)
def test_a_region_that_carries_less_has_a_row_of_its_own(
    base_cap, region_cap, region_row
):
    country = CountryFactory(num_regions=0)
    RegionFactory(country=country)
    crete = RegionFactory(country=country)
    enable_rate(country, max_weight_grams=base_cap)
    ShippingRateFactory(
        provider=ShippingProvider.objects.get(code="flat_rate"),
        zone=ShippingZoneFactory(country=country, regions=[crete]),
        max_weight_grams=region_cap,
    )

    expected = [
        {
            "region_codes": [],
            "excluded_region_codes": [],
            "max_weight_grams": base_cap,
        }
    ]
    if region_row:
        expected.append(
            {
                "region_codes": [crete.alpha],
                "excluded_region_codes": [],
                "max_weight_grams": region_cap,
            }
        )
    assert (
        _rows(
            country,
            "region_codes",
            "excluded_region_codes",
            "max_weight_grams",
        )
        == expected
    )


def test_a_carrier_that_reaches_a_region_the_base_zone_does_not_offer_it_in():
    """The base carrier skips Crete, another delivers there alone."""
    country = CountryFactory(num_regions=0)
    RegionFactory(country=country)
    crete = RegionFactory(country=country)
    enable_rate(country)
    other = ShippingProviderFactory(code="rows_islands", priority=3)
    ShippingRateFactory(
        provider=other,
        zone=ShippingZoneFactory(country=country, regions=[crete]),
        price=Decimal("8.00"),
    )

    with registered_carrier(other.code):
        rows = _rows(
            country,
            "provider_code",
            "region_codes",
            "excluded_region_codes",
        )

    assert rows == [
        {
            "provider_code": "flat_rate",
            "region_codes": [],
            "excluded_region_codes": [crete.alpha],
        },
        {
            "provider_code": other.code,
            "region_codes": [crete.alpha],
            "excluded_region_codes": [],
        },
    ]


def test_an_exclusion_change_purges_the_policy():
    """A save or delete of an exclusion marks the surface the policy and
    the checkout options are cached under."""
    codes = surfaces_invalidated_by(PayWayShippingExclusion)

    assert "shipping" in expand_with_related(codes)
