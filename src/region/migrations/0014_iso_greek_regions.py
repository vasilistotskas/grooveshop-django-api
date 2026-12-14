"""Replace the twelve Greek regions of ``0009`` with the fourteen of
ISO 3166-2:GR (``region.data.greece``).

``0009``'s codes are not ISO ones, and its «Αιγαίο» (``GR-12``) merged
the North and South Aegean. In one transaction this creates the ISO rows,
repoints every column that names an old code, in the public schema and in
every store's, and deletes the old rows. Each old code but ``GR-12`` has
one ISO code. A ``GR-12`` order, address or account takes the region its
own postcode names; if one names none, or two, the migration raises and
lists the rows, so a deploy never guesses. A ``GR-12`` shipping-zone row
has no postcode and covered both Aegean regions, so it becomes one row for
each.

One release is safe although rows are deleted:

* the release still serving reads regions and names whichever code it
  read; every reference stays valid at every step, and nothing it does
  needs an old code to exist;
* the delete cannot wait for a later release: until then the old and the
  new codes would both be offered, and new rows would keep naming old
  ones;
* ``migrate_schemas`` migrates the public schema, where this runs, before
  any store's, so it meets each store as the serving release left it. A
  table a store does not have yet holds nothing to repoint;
* the old rows are locked first. A concurrent write naming one either
  commits before the lock is granted, and is repointed, or waits and then
  fails its foreign-key check.

``RunPython`` is not classified by ``migration_preflight``
(``docs/migrations.md``); the above is its review. Rolling the image back
keeps the ISO rows, which the previous release reads like any others, so
the reverse does nothing.

The raw SQL sends no signal, so the cache surfaces that render regions are
marked stale by hand.
"""

from django.db import migrations
from django_tenants.utils import get_public_schema_name
from psycopg import sql

from core.cache.invalidation import mark_model_stale
from region.data.greece import (
    GREEK_REGIONS,
    GreekRegionCode,
    region_for_postcode,
)
from region.models import Region as LiveRegion

COUNTRY_ALPHA_2 = "GR"

#: ``0009``'s code -> ISO 3166-2:GR, for every old region but «Αιγαίο».
NEW_CODES = {
    "GR-14": GreekRegionCode.ATTICA,
    "GR-17": GreekRegionCode.CENTRAL_MACEDONIA,
    "GR-6": GreekRegionCode.THESSALY,
    "GR-8": GreekRegionCode.WEST_GREECE,
    "GR-13": GreekRegionCode.CRETE,
    "GR-10": GreekRegionCode.PELOPONNESE,
    "GR-15": GreekRegionCode.EAST_MACEDONIA_AND_THRACE,
    "GR-9": GreekRegionCode.CENTRAL_GREECE,
    "GR-5": GreekRegionCode.EPIRUS,
    "GR-4": GreekRegionCode.WEST_MACEDONIA,
    "GR-7": GreekRegionCode.IONIAN_ISLANDS,
}
MERGED_AEGEAN = "GR-12"
OLD_CODES = [*NEW_CODES, MERGED_AEGEAN]

#: The tables with a ``region_id`` and a postcode to read it from.
ADDRESS_TABLES = ("order_order", "user_useraddress", "user_useraccount")
#: The tables with a ``region_id`` and no postcode, with their other
#: columns (the history table's ``m2m_history_id`` fills itself).
ZONE_TABLES = {
    "shipping_shippingzoneregion": ("zone_id",),
    "shipping_historicalshippingzoneregion": ("id", "zone_id", "history_id"),
}


def _table(cursor, schema: str, name: str) -> sql.Identifier | None:
    """``schema.name``, or ``None`` where that schema has no such table: a
    store not provisioned yet, or an app the public schema does not hold."""
    table = sql.Identifier(schema, name)
    cursor.execute("SELECT to_regclass(%s)", [table.as_string(cursor.cursor)])
    return table if cursor.fetchone()[0] is not None else None


def _repoint_addresses(cursor, schema: str, name: str) -> list[str]:
    """Repoint one address table; return its ``GR-12`` rows whose postcode
    names no single region."""
    table = _table(cursor, schema, name)
    if table is None:
        return []
    for old, new in NEW_CODES.items():
        cursor.execute(
            sql.SQL(
                "UPDATE {} SET region_id = %s WHERE region_id = %s"
            ).format(table),
            [str(new), old],
        )
    cursor.execute(
        sql.SQL(
            "SELECT id, zipcode FROM {} WHERE region_id = %s ORDER BY id"
        ).format(table),
        [MERGED_AEGEAN],
    )
    unresolved = []
    for row_id, zipcode in cursor.fetchall():
        code = region_for_postcode(zipcode)
        if code is None:
            unresolved.append(f"{schema}.{name} id={row_id}")
            continue
        cursor.execute(
            sql.SQL("UPDATE {} SET region_id = %s WHERE id = %s").format(table),
            [str(code), row_id],
        )
    return unresolved


def _repoint_zones(
    cursor, schema: str, name: str, columns: tuple[str, ...]
) -> None:
    table = _table(cursor, schema, name)
    if table is None:
        return
    for old, new in NEW_CODES.items():
        cursor.execute(
            sql.SQL(
                "UPDATE {} SET region_id = %s WHERE region_id = %s"
            ).format(table),
            [str(new), old],
        )
    copied = sql.SQL(", ").join(map(sql.Identifier, columns))
    cursor.execute(
        sql.SQL(
            "INSERT INTO {table} ({columns}, region_id) "
            "SELECT {columns}, %s FROM {table} WHERE region_id = %s"
        ).format(table=table, columns=copied),
        [str(GreekRegionCode.SOUTH_AEGEAN), MERGED_AEGEAN],
    )
    cursor.execute(
        sql.SQL("UPDATE {} SET region_id = %s WHERE region_id = %s").format(
            table
        ),
        [str(GreekRegionCode.NORTH_AEGEAN), MERGED_AEGEAN],
    )


def _create_iso_regions(apps, alias: str, country) -> None:
    Region = apps.get_model("region", "Region")
    RegionTranslation = apps.get_model("region", "RegionTranslation")
    for data in GREEK_REGIONS:
        prefixes = list(data.postcode_prefixes)
        # A row someone made by hand keeps its order and names.
        region, _created = Region.objects.using(alias).update_or_create(
            alpha=str(data.code),
            defaults={"postcode_prefixes": prefixes},
            create_defaults={
                "country": country,
                "sort_order": data.sort_order,
                "postcode_prefixes": prefixes,
            },
        )
        for language_code, name in (("el", data.el), ("en", data.en)):
            RegionTranslation.objects.using(alias).get_or_create(
                master=region,
                language_code=language_code,
                defaults={"name": name},
            )


def replace_greek_regions(apps, schema_editor):
    Country = apps.get_model("country", "Country")
    Tenant = apps.get_model("tenant", "Tenant")
    connection = schema_editor.connection
    alias = connection.alias

    country = (
        Country.objects.using(alias).filter(alpha_2=COUNTRY_ALPHA_2).first()
    )
    if country is None:
        # Deleting a country takes its regions with it: nothing to replace.
        return

    _create_iso_regions(apps, alias, country)

    public = get_public_schema_name()
    stores = (
        Tenant.objects.using(alias)
        .exclude(schema_name=public)
        .order_by("schema_name")
        .values_list("schema_name", flat=True)
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT alpha FROM region_region WHERE alpha = ANY(%s) "
            "ORDER BY alpha FOR UPDATE",
            [OLD_CODES],
        )
        unresolved = []
        # ``user`` is a shared app as well, so the public schema has
        # addresses and accounts of its own.
        for schema in (public, *stores):
            for name in ADDRESS_TABLES:
                unresolved += _repoint_addresses(cursor, schema, name)
            for name, columns in ZONE_TABLES.items():
                _repoint_zones(cursor, schema, name, columns)
        if unresolved:
            raise RuntimeError(
                f"These rows are in {MERGED_AEGEAN} and their postcode "
                "names no single region. Set each one's postcode or "
                f"region, then migrate again: {', '.join(unresolved)}"
            )
        cursor.execute(
            "DELETE FROM region_region_translation WHERE master_id = ANY(%s)",
            [OLD_CODES],
        )
        cursor.execute(
            "DELETE FROM region_region WHERE alpha = ANY(%s)", [OLD_CODES]
        )

    mark_model_stale(LiveRegion)


class Migration(migrations.Migration):
    dependencies = [
        ("region", "0013_region_postcode_prefixes"),
        ("country", "0010_seed_default_country"),
        ("tenant", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(
            replace_greek_regions, migrations.RunPython.noop, elidable=False
        ),
    ]
