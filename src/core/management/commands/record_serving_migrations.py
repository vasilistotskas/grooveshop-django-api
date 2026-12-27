"""Record, in every schema, the migrations of the release that serves it,
and rebuild stale ``BuilderPageText`` rows.

Runs as the Argo CD PostSync hook, which runs only once the sync's resources
are healthy, so this image is the one that serves and no older pod is left.
In ``public`` and every tenant row (``migrate_schemas``'s set) it records
what this image's migration files name of what the schema has applied,
replacing the record before and clearing the markers of the releases that
may have served (``mark_migrations_may_serve``), in one transaction.
``migration_preflight`` judges the next deploy from it
(``core.db.serving_migrations``, ``docs/migrations.md``).

After the serving record commits, it runs ``rebuild_page_text --all-tenants``
so any store whose page-text rows were extracted with an older pinned
catalogue gets rebuilt and re-indexed without waiting for the next publish
(``docs/builder/brain.md``).
"""

from __future__ import annotations

from django.core import management
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections

from core.db.serving_migrations import write_every_schema, write_record
from core.management.tenant_mixin import NO_ACTIVE_TENANTS_RETURNCODE


class Command(BaseCommand):
    help = (
        "Record in every schema the migrations of the release that serves "
        "it, for migration_preflight, and rebuild stale builder page text. "
        "Run after a sync is healthy."
    )

    def handle(self, *args, **options):
        connection = connections[DEFAULT_DB_ALIAS]
        for schema_name, count in write_every_schema(connection, write_record):
            if count is None:
                self.stdout.write(f"{schema_name}: gone, skipped")
            else:
                self.stdout.write(f"{schema_name}: {count} recorded")
        self._rebuild_page_text()

    def _rebuild_page_text(self) -> None:
        try:
            management.call_command(
                "rebuild_page_text",
                all_tenants=True,
                stdout=self.stdout,
                stderr=self.stderr,
            )
        except CommandError as error:
            if error.returncode == NO_ACTIVE_TENANTS_RETURNCODE:
                return
            raise
