"""The database as ``region.0009`` left it, and ``region.0014`` run over
it, for the migration's tests in both lanes."""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection

from country.models import Country

migration = import_module("region.migrations.0014_iso_greek_regions")


def seed_old_greek_regions() -> None:
    """Swap the ISO Greek regions of the test database for the twelve of
    ``0009``. Run in the public schema."""
    Country.objects.get_or_create(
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


def replace_greek_regions() -> None:
    """``0014`` as a deploy runs it, foreign keys checked as its commit
    would."""
    migration.replace_greek_regions(
        apps, SimpleNamespace(connection=connection)
    )
    connection.check_constraints()
