"""Replace the twelve Greek regions of ``0009`` with the fourteen of
ISO 3166-2:GR.

``0009``'s codes are not ISO ones, and its «Αιγαίο» (``GR-12``) merged
the North and South Aegean. In one transaction this creates the ISO rows,
repoints every column that names an old code, in the public schema and in
every store's, and deletes the old rows. Each old code but ``GR-12`` has
one ISO code. A ``GR-12`` order takes the region its own postcode names; if
it names none, or two, the migration raises and lists the rows, so a deploy
never guesses (an order's region is part of its record). A saved address or
an account is a profile hint, never a reason to stop a deploy: one whose
postcode names no single region loses its region, is counted and logged at
WARNING, and the customer picks it again. A ``GR-12`` shipping-zone row has
no postcode and covered both Aegean regions, so it becomes one row for each;
a Central Macedonia zone row also gains Mount Athos (``GR-69``), whose
postcodes were Central Macedonia's until now.

The data is frozen in ``_iso_greek_regions_data``, a copy of
``region.data.greece`` as it was when this was written: the migration does
the same on every database however the app's list changes later. What
references a region comes from the database (the foreign keys PostgreSQL
holds on ``public.region_region``, every schema they live in), so a table
added since ``0009`` is repointed without being named here. One table is
named because no constraint says so: simple-history's shipping-zone-region
table keeps a plain ``region_id`` (history never constrains its foreign
keys).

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
  fails its foreign-key check;
* a checkout form open during the deploy minute may send an old code once.
  It is refused as an unknown region (``region_invalid``) and a reload
  fixes it: the old rows are gone and the order is never created with one.

A zone's history keeps one record per change, so a split ``GR-12`` row
copies its link-row ``id`` and ``history_id``: the North and South Aegean
history rows share the original link-row id (nothing makes it unique there).

``RunPython`` is not classified by ``migration_preflight``
(``docs/migrations.md``); the above is its review. Rolling the image back
keeps the ISO rows, which the previous release reads like any others, so
the reverse does nothing.

The raw SQL sends no signal, so the cache surfaces that render regions are
marked stale by hand, through the live ``Region`` model: that is the app's
own cache, not data the migration must keep as it was.
"""

import logging

from django.apps import apps as live_apps
from django.db import migrations
from django_tenants.utils import get_public_schema_name
from psycopg import sql

from core.cache.invalidation import mark_model_stale
from region.migrations._iso_greek_regions_data import (
    CENTRAL_MACEDONIA,
    GREEK_REGIONS,
    MERGED_AEGEAN,
    MOUNT_ATHOS,
    NEW_CODES,
    NORTH_AEGEAN,
    OLD_CODES,
    SOUTH_AEGEAN,
    region_for_postcode,
)

logger = logging.getLogger(__name__)

COUNTRY_ALPHA_2 = "GR"

REGION_TABLE = "region_region"
#: Deleted with the old rows, not repointed.
TRANSLATION_TABLE = "region_region_translation"

#: A customer's own saved region, a hint they can pick again: where its
#: postcode names no single region it is cleared, never a reason to stop.
PROFILE_HINT_TABLES = ("user_useraccount", "user_useraddress")
#: The tables with a ``region_id`` and no postcode, whose ``GR-12`` row
#: becomes one per Aegean region, with their other columns (the history
#: table's ``m2m_history_id`` fills itself).
ZONE_TABLES = {
    "shipping_shippingzoneregion": ("zone_id",),
    "shipping_historicalshippingzoneregion": ("id", "zone_id", "history_id"),
}
#: The zone table whose history table carries no foreign-key constraint.
HISTORY_OF = {
    "shipping_shippingzoneregion": "shipping_historicalshippingzoneregion"
}
#: The column of a table that holds a postcode to read the region from.
POSTCODE_COLUMN = "zipcode"

REFERENCES = """
SELECT n.nspname, c.relname, a.attname
FROM pg_constraint AS con
JOIN pg_class AS c ON c.oid = con.conrelid
JOIN pg_namespace AS n ON n.oid = c.relnamespace
JOIN pg_attribute AS a
  ON a.attrelid = con.conrelid AND a.attnum = con.conkey[1]
WHERE con.contype = 'f'
  AND con.confrelid = to_regclass(%s)
  AND (n.nspname, c.relname) <> (%s, %s)
ORDER BY n.nspname, c.relname, a.attname
"""


def _exists(cursor, table: sql.Identifier) -> bool:
    cursor.execute("SELECT to_regclass(%s)", [table.as_string(cursor.cursor)])
    return cursor.fetchone()[0] is not None


def _region_references(cursor, public: str) -> list[tuple[str, str, str]]:
    """``(schema, table, column)`` of every foreign key on the region table,
    in every schema, in a stable order: what each store has provisioned."""
    cursor.execute(
        REFERENCES,
        [
            sql.Identifier(public, REGION_TABLE).as_string(cursor.cursor),
            public,
            TRANSLATION_TABLE,
        ],
    )
    references = cursor.fetchall()
    for schema, name, column in list(references):
        history = HISTORY_OF.get(name)
        if history and _exists(cursor, sql.Identifier(schema, history)):
            references.append((schema, history, column))
    return references


def _repoint_codes(cursor, table: sql.Identifier, column: str) -> None:
    for old, new in NEW_CODES.items():
        cursor.execute(
            sql.SQL("UPDATE {} SET {} = %s WHERE {} = %s").format(
                table, sql.Identifier(column), sql.Identifier(column)
            ),
            [new, old],
        )


def _has_postcode(cursor, schema: str, name: str) -> bool:
    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = %s AND column_name = %s)",
        [schema, name, POSTCODE_COLUMN],
    )
    return cursor.fetchone()[0]


def _resolve_aegean_rows(
    cursor, schema: str, name: str, column: str
) -> tuple[list[str], list[int]]:
    """Give each ``GR-12`` row the region of its postcode. Return the rows
    whose postcode names no single region and that must stop the migration,
    and the ids of the ones that were cleared instead."""
    table = sql.Identifier(schema, name)
    region = sql.Identifier(column)
    if not _has_postcode(cursor, schema, name):
        cursor.execute(
            sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
                table, region
            ),
            [MERGED_AEGEAN],
        )
        count = cursor.fetchone()[0]
        return (
            [f"{schema}.{name} ({count} rows, no postcode)"] if count else [],
            [],
        )
    cursor.execute(
        sql.SQL("SELECT id, {} FROM {} WHERE {} = %s ORDER BY id").format(
            sql.Identifier(POSTCODE_COLUMN), table, region
        ),
        [MERGED_AEGEAN],
    )
    unresolved: list[str] = []
    cleared: list[int] = []
    for row_id, postcode in cursor.fetchall():
        code = region_for_postcode(postcode)
        if code is None and name in PROFILE_HINT_TABLES:
            cleared.append(row_id)
        elif code is None:
            unresolved.append(f"{schema}.{name} id={row_id}")
            continue
        cursor.execute(
            sql.SQL("UPDATE {} SET {} = %s WHERE id = %s").format(
                table, region
            ),
            [code, row_id],
        )
    return unresolved, cleared


def _split_zone_rows(
    cursor, table: sql.Identifier, name: str, column: str
) -> None:
    """Keep what each zone reached: its ``GR-12`` rows become one per Aegean
    region, and each Central Macedonia row (already repointed from
    ``GR-17``; nothing else can name ``GR-B`` yet) gains a Mount Athos row.
    """
    region = sql.Identifier(column)
    columns = sql.SQL(", ").join(map(sql.Identifier, ZONE_TABLES[name]))
    copy = sql.SQL(
        "INSERT INTO {table} ({columns}, {region}) "
        "SELECT {columns}, %s FROM {table} WHERE {region} = %s"
    ).format(table=table, columns=columns, region=region)
    cursor.execute(copy, [MOUNT_ATHOS, CENTRAL_MACEDONIA])
    cursor.execute(copy, [SOUTH_AEGEAN, MERGED_AEGEAN])
    cursor.execute(
        sql.SQL("UPDATE {} SET {} = %s WHERE {} = %s").format(
            table, region, region
        ),
        [NORTH_AEGEAN, MERGED_AEGEAN],
    )


def _create_iso_regions(apps, alias: str, country) -> None:
    Region = apps.get_model("region", "Region")
    RegionTranslation = apps.get_model("region", "RegionTranslation")
    for data in GREEK_REGIONS:
        prefixes = list(data.postcode_prefixes)
        # A row someone made by hand keeps its order and names.
        region, _created = Region.objects.using(alias).update_or_create(
            alpha=data.code,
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
    connection = schema_editor.connection
    alias = connection.alias

    country = (
        Country.objects.using(alias).filter(alpha_2=COUNTRY_ALPHA_2).first()
    )
    if country is None:
        # Deleting a country takes its regions with it: nothing to replace.
        return

    _create_iso_regions(apps, alias, country)

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT alpha FROM region_region WHERE alpha = ANY(%s) "
            "ORDER BY alpha FOR UPDATE",
            [list(OLD_CODES)],
        )
        unresolved: list[str] = []
        references = _region_references(cursor, get_public_schema_name())
        for schema, name, column in references:
            table = sql.Identifier(schema, name)
            _repoint_codes(cursor, table, column)
            if name in ZONE_TABLES:
                _split_zone_rows(cursor, table, name, column)
                continue
            blocking, cleared = _resolve_aegean_rows(
                cursor, schema, name, column
            )
            unresolved += blocking
            if cleared:
                logger.warning(
                    "%s.%s: %d rows were in %s and their postcode names no "
                    "single region, so their region is cleared (ids %s)",
                    schema,
                    name,
                    len(cleared),
                    MERGED_AEGEAN,
                    ", ".join(map(str, cleared)),
                )
        if unresolved:
            raise RuntimeError(
                f"These rows are in {MERGED_AEGEAN} and their postcode "
                "names no single region. Set each one's postcode or "
                f"region, then migrate again: {', '.join(unresolved)}"
            )
        cursor.execute(
            "DELETE FROM region_region_translation WHERE master_id = ANY(%s)",
            [list(OLD_CODES)],
        )
        cursor.execute(
            "DELETE FROM region_region WHERE alpha = ANY(%s)",
            [list(OLD_CODES)],
        )

    mark_model_stale(live_apps.get_model("region", "Region"))


class Migration(migrations.Migration):
    dependencies = [
        ("region", "0013_region_postcode_prefixes"),
        ("country", "0010_seed_default_country"),
    ]

    operations = [
        migrations.RunPython(
            replace_greek_regions, migrations.RunPython.noop, elidable=False
        ),
    ]
