"""``region.0014``: the twelve Greek regions of ``0009`` become the
fourteen of ISO 3166-2:GR, and every row that named an old one follows.

The main lane holds every table in ``public``, so this covers each column
and each rule; ``tests_mt/test_iso_greek_regions_migration.py`` covers
reaching into a store's own schema.
"""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from unittest import mock

import pytest
from django.apps import apps
from django.db import connection

from core.cache import invalidation
from country.models import Country
from order.factories.order import OrderFactory
from order.models.order import Order
from region.models import Region
from shipping.factories import ShippingZoneFactory
from shipping.models import ShippingZone, ShippingZoneRegion
from tests.utils.greek_regions import (
    replace_greek_regions,
    seed_old_greek_regions,
)
from user.factories.account import UserAccountFactory
from user.factories.address import UserAddressFactory
from user.models.account import UserAccount
from user.models.address import UserAddress

OLD_TO_ISO = {
    "GR-14": "GR-I",
    "GR-17": "GR-B",
    "GR-6": "GR-E",
    "GR-8": "GR-G",
    "GR-13": "GR-M",
    "GR-10": "GR-J",
    "GR-15": "GR-A",
    "GR-9": "GR-H",
    "GR-5": "GR-D",
    "GR-4": "GR-C",
    "GR-7": "GR-F",
}
ISO_CODES = [f"GR-{letter}" for letter in "ABCDEFGHIJKLM"] + ["GR-69"]
CYPRUS_CODES = [f"CY-0{number}" for number in range(1, 7)]

HistoricalZoneRegion = apps.get_model(
    "shipping", "HistoricalShippingZoneRegion"
)


def _codes(queryset) -> list[str]:
    return sorted(queryset.values_list("region_id", flat=True))


def _cyprus() -> list[tuple]:
    return list(
        Region.objects.filter(country_id="CY")
        .order_by("alpha")
        .values_list("alpha", "sort_order", "postcode_prefixes", "updated_at")
    )


@pytest.fixture
def old_regions(db):
    seed_old_greek_regions()
    Country.objects.get_or_create(
        alpha_2="CY", defaults={"alpha_3": "CYP", "phone_code": 357}
    )
    import_module(
        "region.migrations.0010_seed_cyprus_regions"
    ).seed_cyprus_regions(apps, SimpleNamespace(connection=connection))


def _order(region: str, zipcode: str):
    return OrderFactory(
        country_id="GR",
        region=Region.objects.get(alpha=region),
        zipcode=zipcode,
        num_order_items=0,
    )


def _address(user, region: str, zipcode: str):
    return UserAddressFactory(
        user=user,
        title=f"{region} {zipcode}",
        country_id="GR",
        region=Region.objects.get(alpha=region),
        zipcode=zipcode,
    )


def _account(region: str, zipcode: str):
    return UserAccountFactory(
        country_id="GR",
        region=Region.objects.get(alpha=region),
        zipcode=zipcode,
    )


@pytest.mark.usefixtures("old_regions")
class TestTheRegionsAreReplaced:
    def test_the_old_rows_give_way_to_the_iso_ones(self):
        cyprus = _cyprus()

        replace_greek_regions()

        greek = Region.objects.filter(country_id="GR").order_by("sort_order")
        assert sorted(region.alpha for region in greek) == sorted(ISO_CODES)
        assert [region.sort_order for region in greek] == list(range(1, 15))
        names = {
            region.alpha: {
                translation.language_code: translation.name
                for translation in region.translations.all()
            }
            for region in greek
        }
        assert names["GR-I"] == {"el": "Αττική", "en": "Attica"}
        assert names["GR-K"] == {"el": "Βόρειο Αιγαίο", "en": "North Aegean"}
        assert names["GR-L"] == {"el": "Νότιο Αιγαίο", "en": "South Aegean"}
        assert all(set(by_code) == {"el", "en"} for by_code in names.values())
        assert Region.objects.get(alpha="GR-69").postcode_prefixes == [
            "63086",
            "63087",
        ]
        assert _cyprus() == cyprus
        assert [row[0] for row in cyprus] == CYPRUS_CODES

    def test_every_old_code_is_repointed_to_its_iso_one(self):
        user = UserAccountFactory()
        addresses = {old: _address(user, old, "10679").pk for old in OLD_TO_ISO}
        order = _order("GR-14", "10679")
        account = _account("GR-17", "54622")

        replace_greek_regions()

        assert {
            old: UserAddress.objects.get(pk=pk).region_id
            for old, pk in addresses.items()
        } == OLD_TO_ISO
        assert Order.objects.get(pk=order.pk).region_id == "GR-I"
        assert UserAccount.objects.get(pk=account.pk).region_id == "GR-B"

    @pytest.mark.parametrize(
        ("zipcode", "expected"),
        [
            ("81100", "GR-K"),
            ("851 00", "GR-L"),
            ("54622", "GR-B"),
        ],
    )
    def test_an_aegean_row_takes_the_region_of_its_postcode(
        self, zipcode, expected
    ):
        order = _order("GR-12", zipcode)
        address = _address(UserAccountFactory(), "GR-12", zipcode)
        account = _account("GR-12", zipcode)

        replace_greek_regions()

        assert Order.objects.get(pk=order.pk).region_id == expected
        assert UserAddress.objects.get(pk=address.pk).region_id == expected
        assert UserAccount.objects.get(pk=account.pk).region_id == expected

    def test_an_aegean_zone_row_becomes_one_per_aegean_region(self):
        zone = ShippingZoneFactory(
            country=Country.objects.get(alpha_2="GR"),
            regions=list(Region.objects.filter(alpha__in=["GR-12", "GR-13"])),
        )
        rows = HistoricalZoneRegion.objects.filter(zone_id=zone.pk)
        assert _codes(rows) == ["GR-12", "GR-13"]

        replace_greek_regions()

        assert _codes(ShippingZoneRegion.objects.filter(zone=zone)) == [
            "GR-K",
            "GR-L",
            "GR-M",
        ]
        assert _codes(rows) == ["GR-K", "GR-L", "GR-M"]
        # One history record still holds the whole set.
        assert len(set(rows.values_list("history_id", flat=True))) == 1

    def test_unclear_aegean_rows_stop_the_migration_and_are_listed(self):
        order = _order("GR-12", "39000")
        address = _address(UserAccountFactory(), "GR-12", "47040")
        account = _account("GR-12", "")

        with pytest.raises(RuntimeError) as error:
            replace_greek_regions()

        message = str(error.value)
        assert f"public.order_order id={order.pk}" in message
        assert f"public.user_useraddress id={address.pk}" in message
        assert f"public.user_useraccount id={account.pk}" in message
        assert Region.objects.filter(alpha="GR-12").exists()

    def test_a_second_run_changes_nothing(self):
        zone = ShippingZoneFactory(
            country=Country.objects.get(alpha_2="GR"),
            regions=[Region.objects.get(alpha="GR-12")],
        )

        replace_greek_regions()
        replace_greek_regions()

        assert Region.objects.filter(country_id="GR").count() == 14
        assert _codes(ShippingZoneRegion.objects.filter(zone=zone)) == [
            "GR-K",
            "GR-L",
        ]

    def test_the_region_surfaces_are_marked_stale(self, settings):
        settings.DISABLE_CACHE = False

        with mock.patch.object(invalidation, "_mark_stale_everywhere") as mark:
            replace_greek_regions()

        assert {call.args[0] for call in mark.call_args_list} >= {
            "regions_countries",
            "shipping",
        }


@pytest.mark.django_db
def test_nothing_happens_where_greece_was_deleted():
    ShippingZone.objects.all().delete()
    Country.objects.filter(alpha_2="GR").delete()

    replace_greek_regions()

    assert not Region.objects.filter(alpha__startswith="GR-").exists()
