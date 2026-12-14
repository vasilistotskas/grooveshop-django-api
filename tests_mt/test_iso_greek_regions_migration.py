"""``region.0014`` runs once, in the public schema, and reaches every
store's own tables from there (and the platform's own accounts)."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db import connection
from django_tenants.utils import schema_context

from country.models import Country
from order.factories.order import OrderFactory
from order.models.order import Order
from region.models import Region
from shipping.factories import ShippingZoneFactory
from shipping.models import ShippingZoneRegion
from tests.utils.greek_regions import (
    historical_apps,
    replace_greek_regions,
    seed_old_greek_regions,
)
from user.factories.account import UserAccountFactory
from user.factories.address import UserAddressFactory
from user.models.account import UserAccount
from user.models.address import UserAddress


def _region(alpha: str):
    return Region.objects.get(alpha=alpha)


def _store_order(region: str, zipcode: str):
    return OrderFactory(
        user=None,
        pay_way=None,
        country_id="GR",
        region=_region(region),
        zipcode=zipcode,
        num_order_items=0,
    )


@pytest.mark.django_db
def test_a_stores_rows_and_the_platforms_follow_the_new_codes(mt_tenant):
    state = historical_apps()
    seed_old_greek_regions(state)
    platform_account = UserAccountFactory(
        country_id="GR", region=_region("GR-12"), zipcode="85100"
    )
    with schema_context(mt_tenant.schema_name):
        orders = [
            _store_order(region, zipcode).pk
            for region, zipcode in (
                ("GR-14", "10679"),
                ("GR-12", "81100"),
                ("GR-12", "85100"),
                ("GR-12", "54622"),
            )
        ]
        account = UserAccountFactory(
            country_id="GR", region=_region("GR-17"), zipcode="54622"
        )
        address = UserAddressFactory(
            user=account,
            country_id="GR",
            region=_region("GR-12"),
            zipcode="81100",
        )
        zone = ShippingZoneFactory(
            country=Country.objects.get(alpha_2="GR"),
            regions=[_region("GR-12")],
        )

    replace_greek_regions(state)

    assert UserAccount.objects.get(pk=platform_account.pk).region_id == "GR-L"
    assert not Region.objects.filter(alpha__in=["GR-12", "GR-14"]).exists()
    with schema_context(mt_tenant.schema_name):
        assert [Order.objects.get(pk=pk).region_id for pk in orders] == [
            "GR-I",
            "GR-K",
            "GR-L",
            "GR-B",
        ]
        assert UserAccount.objects.get(pk=account.pk).region_id == "GR-B"
        assert UserAddress.objects.get(pk=address.pk).region_id == "GR-K"
        history = apps.get_model("shipping", "HistoricalShippingZoneRegion")
        for rows in (
            ShippingZoneRegion.objects.filter(zone=zone),
            history.objects.filter(zone_id=zone.pk),
        ):
            assert sorted(rows.values_list("region_id", flat=True)) == [
                "GR-K",
                "GR-L",
            ]


@pytest.mark.django_db
def test_an_unclear_row_in_a_store_is_listed_with_its_schema(mt_tenant):
    state = historical_apps()
    seed_old_greek_regions(state)
    with schema_context(mt_tenant.schema_name):
        order = _store_order("GR-12", "39000")

    with pytest.raises(RuntimeError) as error:
        replace_greek_regions(state)

    assert f"{mt_tenant.schema_name}.order_order id={order.pk}" in str(
        error.value
    )


@pytest.mark.django_db
def test_a_table_only_a_store_has_is_found_from_the_database(mt_tenant):
    state = historical_apps()
    seed_old_greek_regions(state)
    schema = mt_tenant.schema_name
    with connection.cursor() as cursor:
        cursor.execute(
            f'CREATE TABLE "{schema}".zz_region_reference '
            "(id serial PRIMARY KEY, region_id varchar(10) "
            "REFERENCES public.region_region (alpha))"
        )
        cursor.execute(
            f'INSERT INTO "{schema}".zz_region_reference (region_id) '
            "VALUES ('GR-14'), ('GR-13')"
        )

    replace_greek_regions(state)

    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT region_id FROM "{schema}".zz_region_reference ORDER BY id'
        )
        assert [row[0] for row in cursor.fetchall()] == ["GR-I", "GR-M"]
