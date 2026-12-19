"""Mark, in every schema, the migrations of a release that may now serve.

Runs as the last step of the Argo CD PreSync hook, after every migration
step of the deploy finished: from here on the rollout can put this image's
pods beside the old ones, or in their place, before any PostSync hook
confirms it. In ``public`` and every tenant row it adds a marker of what
this image's migration graph holds of what the schema has applied, in one
transaction. ``migration_preflight`` judges a deploy from the record and
from every pending marker; ``record_serving_migrations`` clears them
(``core.db.serving_migrations``, ``docs/migrations.md``).
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS, connections

from core.db.serving_migrations import write_every_schema, write_unconfirmed


class Command(BaseCommand):
    help = (
        "Mark in every schema the migrations of this release as ones that "
        "may serve, for migration_preflight. Run once migrate succeeded."
    )

    def handle(self, *args, **options):
        connection = connections[DEFAULT_DB_ALIAS]
        for schema_name, count in write_every_schema(
            connection, write_unconfirmed
        ):
            if count is None:
                self.stdout.write(f"{schema_name}: gone, skipped")
            else:
                self.stdout.write(f"{schema_name}: {count} marked")
