"""``region.0014``: the twelve Greek regions of ``0009`` become the
fourteen of ISO 3166-2:GR, and every row that named an old one follows.

The main lane holds every table in ``public``, so this covers each column
and each rule; ``tests_mt/test_iso_greek_regions_migration.py`` covers
reaching into a store's own schema.
"""

from __future__ import annotations

import logging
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
    historical_apps,
    migration,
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


REFERENCE_TABLE = "zz_region_reference"


def _reference_table(column: str, *, postcode: bool = False) -> None:
    """A table the migration was never told about, with a foreign key to
    the region table."""
    with connection.cursor() as cursor:
        cursor.execute(
            f"CREATE TABLE {REFERENCE_TABLE} (id serial PRIMARY KEY, "
            f"{column} varchar(10) REFERENCES region_region (alpha)"
            + (", zipcode varchar(12) NOT NULL DEFAULT ''" if postcode else "")
            + ")"
        )


def _reference_rows(column: str, *regions, postcode: str = "") -> None:
    with connection.cursor() as cursor:
        for region in regions:
            if postcode:
                cursor.execute(
                    f"INSERT INTO {REFERENCE_TABLE} ({column}, zipcode) "
                    "VALUES (%s, %s)",
                    [region, postcode],
                )
            else:
                cursor.execute(
                    f"INSERT INTO {REFERENCE_TABLE} ({column}) VALUES (%s)",
                    [region],
                )


def _reference_regions() -> list[str | None]:
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {REFERENCE_TABLE} ORDER BY id")
        return [row[1] for row in cursor.fetchall()]


def _codes(queryset) -> list[str]:
    return sorted(queryset.values_list("region_id", flat=True))


def _cyprus() -> list[tuple]:
    return list(
        Region.objects.filter(country_id="CY")
        .order_by("alpha")
        .values_list("alpha", "sort_order", "postcode_prefixes", "updated_at")
    )


@pytest.fixture
def state(db):
    """The historical apps ``0014`` runs against."""
    return historical_apps()


@pytest.fixture
def old_regions(state):
    seed_old_greek_regions(state)
    Country.objects.get_or_create(
        alpha_2="CY", defaults={"alpha_3": "CYP", "phone_code": 357}
    )
    import_module(
        "region.migrations.0010_seed_cyprus_regions"
    ).seed_cyprus_regions(state, SimpleNamespace(connection=connection))
    return state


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


class TestTheRegionsAreReplaced:
    def test_the_old_rows_give_way_to_the_iso_ones(self, old_regions):
        cyprus = _cyprus()

        replace_greek_regions(old_regions)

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

    def test_every_old_code_is_repointed_to_its_iso_one(self, old_regions):
        user = UserAccountFactory()
        addresses = {old: _address(user, old, "10679").pk for old in OLD_TO_ISO}
        order = _order("GR-14", "10679")
        account = _account("GR-17", "54622")

        replace_greek_regions(old_regions)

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
        self, old_regions, zipcode, expected
    ):
        order = _order("GR-12", zipcode)
        address = _address(UserAccountFactory(), "GR-12", zipcode)
        account = _account("GR-12", zipcode)

        replace_greek_regions(old_regions)

        assert Order.objects.get(pk=order.pk).region_id == expected
        assert UserAddress.objects.get(pk=address.pk).region_id == expected
        assert UserAccount.objects.get(pk=account.pk).region_id == expected

    def test_an_aegean_zone_row_becomes_one_per_aegean_region(
        self, old_regions
    ):
        zone = ShippingZoneFactory(
            country=Country.objects.get(alpha_2="GR"),
            regions=list(Region.objects.filter(alpha__in=["GR-12", "GR-13"])),
        )
        rows = HistoricalZoneRegion.objects.filter(zone_id=zone.pk)
        assert _codes(rows) == ["GR-12", "GR-13"]

        replace_greek_regions(old_regions)

        assert _codes(ShippingZoneRegion.objects.filter(zone=zone)) == [
            "GR-K",
            "GR-L",
            "GR-M",
        ]
        assert _codes(rows) == ["GR-K", "GR-L", "GR-M"]
        # One history record still holds the whole set.
        assert len(set(rows.values_list("history_id", flat=True))) == 1

    def test_a_central_macedonia_zone_row_keeps_mount_athos(self, old_regions):
        # Athos's postcodes were Central Macedonia's in 0009: a zone that
        # covered it reached them and still does.
        zone = ShippingZoneFactory(
            country=Country.objects.get(alpha_2="GR"),
            regions=list(Region.objects.filter(alpha__in=["GR-14", "GR-17"])),
        )
        rows = HistoricalZoneRegion.objects.filter(zone_id=zone.pk)

        replace_greek_regions(old_regions)

        assert _codes(ShippingZoneRegion.objects.filter(zone=zone)) == [
            "GR-69",
            "GR-B",
            "GR-I",
        ]
        assert _codes(rows) == ["GR-69", "GR-B", "GR-I"]
        assert len(set(rows.values_list("history_id", flat=True))) == 1

    def test_an_unclear_order_stops_the_migration_and_is_listed(
        self, old_regions
    ):
        order = _order("GR-12", "39000")
        ambiguous = _order("GR-12", "47040")
        empty = _order("GR-12", "")

        with pytest.raises(RuntimeError) as error:
            replace_greek_regions(old_regions)

        assert str(error.value) == (
            "These rows are in GR-12 and their postcode names no single "
            "region. Set each one's postcode or region, then migrate "
            f"again: public.order_order id={order.pk}, "
            f"public.order_order id={ambiguous.pk}, "
            f"public.order_order id={empty.pk}"
        )
        assert Region.objects.filter(alpha="GR-12").exists()

    def test_a_profile_hint_with_no_region_never_stops_the_migration(
        self, old_regions, caplog
    ):
        user = UserAccountFactory()
        addresses = [
            _address(user, "GR-12", zipcode).pk
            for zipcode in ("39000", "47040", "")
        ]
        resolved = _address(user, "GR-12", "81100")
        accounts = [_account("GR-12", "39000").pk, _account("GR-12", "").pk]
        kept = _account("GR-12", "85100")

        with caplog.at_level(logging.WARNING, logger=migration.__name__):
            replace_greek_regions(old_regions)

        assert [
            UserAddress.objects.get(pk=pk).region_id for pk in addresses
        ] == [None, None, None]
        assert [
            UserAccount.objects.get(pk=pk).region_id for pk in accounts
        ] == [None, None]
        assert UserAddress.objects.get(pk=resolved.pk).region_id == "GR-K"
        assert UserAccount.objects.get(pk=kept.pk).region_id == "GR-L"
        assert not Region.objects.filter(alpha="GR-12").exists()
        cleared = (
            "{}: {} rows were in GR-12 and their postcode names no single "
            "region, so their region is cleared (ids {})"
        )
        assert sorted(record.getMessage() for record in caplog.records) == [
            cleared.format(
                "public.user_useraccount",
                2,
                ", ".join(map(str, sorted(accounts))),
            ),
            cleared.format(
                "public.user_useraddress",
                3,
                ", ".join(map(str, sorted(addresses))),
            ),
        ]

    def test_an_unclear_order_still_stops_it_beside_a_profile_hint(
        self, old_regions
    ):
        order = _order("GR-12", "39000")
        _address(UserAccountFactory(), "GR-12", "39000")

        with pytest.raises(RuntimeError) as error:
            replace_greek_regions(old_regions)

        assert f"public.order_order id={order.pk}" in str(error.value)
        assert "user_useraddress" not in str(error.value)

    def test_a_table_the_migration_never_named_is_repointed(self, old_regions):
        _reference_table("home_region")
        _reference_rows("home_region", "GR-14", "GR-13", None)

        replace_greek_regions(old_regions)

        assert _reference_regions() == ["GR-I", "GR-M", None]

    def test_an_unknown_table_with_a_postcode_follows_it(self, old_regions):
        _reference_table("region_id", postcode=True)
        _reference_rows("region_id", "GR-12", postcode="85100")

        replace_greek_regions(old_regions)

        assert _reference_regions() == ["GR-L"]

    def test_an_unknown_table_stops_it_where_no_postcode_decides(
        self, old_regions
    ):
        _reference_table("region_id")
        _reference_rows("region_id", "GR-12", "GR-12")

        with pytest.raises(RuntimeError) as error:
            replace_greek_regions(old_regions)

        assert str(error.value).endswith(
            "then migrate again: public.zz_region_reference "
            "(2 rows, no postcode)"
        )

    def test_a_second_run_changes_nothing(self, old_regions):
        zone = ShippingZoneFactory(
            country=Country.objects.get(alpha_2="GR"),
            regions=[Region.objects.get(alpha="GR-12")],
        )

        replace_greek_regions(old_regions)
        replace_greek_regions(old_regions)

        assert Region.objects.filter(country_id="GR").count() == 14
        assert _codes(ShippingZoneRegion.objects.filter(zone=zone)) == [
            "GR-K",
            "GR-L",
        ]

    def test_the_region_surfaces_are_marked_stale(self, old_regions, settings):
        settings.DISABLE_CACHE = False

        with mock.patch.object(invalidation, "_mark_stale_everywhere") as mark:
            replace_greek_regions(old_regions)

        assert {call.args[0] for call in mark.call_args_list} >= {
            "regions_countries",
            "shipping",
        }


def test_nothing_happens_where_greece_was_deleted(state):
    ShippingZone.objects.all().delete()
    Country.objects.filter(alpha_2="GR").delete()

    replace_greek_regions(state)

    assert not Region.objects.filter(alpha__startswith="GR-").exists()
