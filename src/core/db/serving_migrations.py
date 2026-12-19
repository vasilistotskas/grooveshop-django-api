"""Which migrations the release that serves a schema has.

A deploy migrates before its pods roll (the Argo CD PreSync hook), so what a
schema has applied is the serving release's migrations only while no deploy
is half done. One that stopped after committing some migrations (a lock
timeout), that failed after ``migrate_schemas`` (a later gate of the hook, the
rollout), or a rollback of the image to an earlier release, leaves migrations
applied that no serving pod has.

``record_serving_migrations`` runs as the PostSync hook, which Argo CD runs
only once the sync's resources are healthy, so the image that runs it is the
one that serves. It records in each schema what that image's migration graph
holds of what the schema has applied. ``migration_preflight`` reads it: a
migration of the deploy's graph that the schema has applied and the record
lacks is not the serving release's (``docs/migrations.md``).

The record is a table of its own in each schema, kept out of the migration
state as ``django_migrations`` is (``MigrationRecorder``), so a schema dropped
with its store takes its record along. Every function takes the connection
and works on the schema it is set to.
"""

from __future__ import annotations

from django.apps.registry import Apps
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper
from django_tenants.utils import get_public_schema_name, get_tenant_model

from core.db.migration_safety import MigrationKey

type Keys = frozenset[MigrationKey]


class ServingMigration(models.Model):
    """One migration the release that serves this schema has applied."""

    app = models.CharField(max_length=255)
    name = models.CharField(max_length=255)

    class Meta:
        apps = Apps()
        app_label = "serving_migrations"
        db_table = "serving_migrations"

    def __str__(self) -> str:
        return f"{self.app}.{self.name}"


def schema_names(connection: BaseDatabaseWrapper) -> list[str]:
    """``public`` first, then every tenant row — ``migrate_schemas``'s set."""
    public = get_public_schema_name()
    connection.set_schema_to_public()
    tenant_model = get_tenant_model()
    if (
        tenant_model._meta.db_table
        not in connection.introspection.table_names()
    ):
        return [public]  # a fresh bring-up: no tenant table yet
    tenants = (
        tenant_model.objects.using(connection.alias)
        .exclude(schema_name=public)
        .order_by("schema_name")
        .values_list("schema_name", flat=True)
    )
    return [public, *tenants]


def use_schema(connection: BaseDatabaseWrapper, schema_name: str) -> None:
    """The search path is the schema alone, as django-tenants'
    ``run_migrations`` sets it while it ensures the recorder table: a schema
    without a table reads as having none, not ``public``'s."""
    connection.set_schema(schema_name, include_public=False)


def _has_table(connection: BaseDatabaseWrapper) -> bool:
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
    return ServingMigration._meta.db_table in tables


def read_record(connection: BaseDatabaseWrapper) -> Keys | None:
    """The record of the schema the connection is set to; ``None`` when it
    has none."""
    if not _has_table(connection):
        return None
    return frozenset(
        ServingMigration.objects.using(connection.alias).values_list(
            "app", "name"
        )
    )


def write_record(connection: BaseDatabaseWrapper, keys: Keys) -> None:
    """Make ``keys`` the record of the schema the connection is set to,
    replacing the one before."""
    if not _has_table(connection):
        with connection.schema_editor() as editor:
            editor.create_model(ServingMigration)
    rows = ServingMigration.objects.using(connection.alias)
    rows.all().delete()
    rows.bulk_create(
        ServingMigration(app=app, name=name) for app, name in sorted(keys)
    )
