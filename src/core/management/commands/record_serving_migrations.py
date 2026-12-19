"""Record, in every schema, the migrations the release that serves it has.

Runs as the Argo CD PostSync hook, which runs only once the sync's resources
are healthy, so this image is the one that serves, rollbacks included. In
``public`` and every tenant row (``migrate_schemas``'s set) it records what
this image's migration graph holds of what the schema has applied, replacing
the record before, in one transaction. ``migration_preflight`` judges the
next deploy from it (``core.db.serving_migrations``, ``docs/migrations.md``).
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.loader import MigrationLoader

from core.db.serving_migrations import (
    Keys,
    schema_names,
    use_schema,
    write_record,
)


def serving_keys(connection: BaseDatabaseWrapper) -> Keys:
    """What this image's graph holds of the applied migrations of the schema
    the connection is set to."""
    loader = MigrationLoader(connection)
    return frozenset(loader.applied_migrations) & frozenset(loader.graph.nodes)


class Command(BaseCommand):
    help = (
        "Record in every schema the migrations of the release that serves "
        "it, for migration_preflight. Run after a sync is healthy."
    )

    def handle(self, *args, **options):
        connection = connections[DEFAULT_DB_ALIAS]
        try:
            records: dict[str, Keys] = {}
            for schema_name in schema_names(connection):
                use_schema(connection, schema_name)
                records[schema_name] = serving_keys(connection)
            with transaction.atomic():
                for schema_name, keys in records.items():
                    use_schema(connection, schema_name)
                    write_record(connection, keys)
                    self.stdout.write(f"{schema_name}: {len(keys)} recorded")
        finally:
            connection.set_schema_to_public()
