"""Record, in every schema, the migrations of the release that serves it.

Runs as the Argo CD PostSync hook, which runs only once the sync's resources
are healthy, so this image is the one that serves and no older pod is left.
In ``public`` and every tenant row (``migrate_schemas``'s set) it records
what this image's migration graph holds of what the schema has applied,
replacing the record before and clearing the markers of the releases that
may have served (``mark_migrations_may_serve``), in one transaction.
``migration_preflight`` judges the next deploy from it
(``core.db.serving_migrations``, ``docs/migrations.md``).
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS, connections

from core.db.serving_migrations import write_every_schema, write_record


class Command(BaseCommand):
    help = (
        "Record in every schema the migrations of the release that serves "
        "it, for migration_preflight. Run after a sync is healthy."
    )

    def handle(self, *args, **options):
        connection = connections[DEFAULT_DB_ALIAS]
        for schema_name, count in write_every_schema(connection, write_record):
            if count is None:
                self.stdout.write(f"{schema_name}: gone, skipped")
            else:
                self.stdout.write(f"{schema_name}: {count} recorded")
