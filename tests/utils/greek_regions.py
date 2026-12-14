"""The database as ``region.0009`` left it, and ``region.0014`` run over
it, for the migration's tests in both lanes.

The migration runs against the historical models of ``region.0013``, the
state a deploy runs it in, never the live app registry."""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace

from django.db import connection
from django.db.migrations.state import StateApps

from tests.utils.migrations import migrate_to

migration = import_module("region.migrations.0014_iso_greek_regions")

BEFORE = ("region", "0013_region_postcode_prefixes")


def historical_apps() -> StateApps:
    """Unapply ``0014`` (the test database is built at the latest
    migration) and return the apps as ``0014``'s ``RunPython`` receives
    them. Run in the public schema."""
    return migrate_to(BEFORE)


def seed_old_greek_regions(apps: StateApps) -> None:
    """Swap the ISO Greek regions of the test database for the twelve of
    ``0009``."""
    apps.get_model("country", "Country").objects.get_or_create(
        alpha_2="GR", defaults={"alpha_3": "GRC", "phone_code": 30}
    )
    # Not through the ORM: its collector reads the store tables, which the
    # public schema does not have under the tenant router.
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM region_region_translation WHERE master_id IN "
            "(SELECT alpha FROM region_region WHERE country_id = 'GR')"
        )
        cursor.execute("DELETE FROM region_region WHERE country_id = 'GR'")
    import_module(
        "region.migrations.0009_seed_default_regions"
    ).seed_default_regions(apps, SimpleNamespace(connection=connection))


def replace_greek_regions(apps: StateApps) -> None:
    """``0014`` as a deploy runs it, foreign keys checked as its commit
    would."""
    migration.replace_greek_regions(
        apps, SimpleNamespace(connection=connection)
    )
    connection.check_constraints()
