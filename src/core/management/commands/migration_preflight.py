"""Refuse a deploy whose pending migrations break the release still serving.

Runs as step 0 of the Argo CD PreSync hook, before ``migrate_schemas``,
and in CI after migrating a database to the base commit. Every schema
``migrate_schemas`` would touch is checked — ``public`` and every tenant
row, active or not — against the serving release's migrations, and nothing
is written. The rules are in ``src/core/db/migration_safety.py`` and
``docs/migrations.md``.

The serving release's migrations are what the schema has applied, less the
migrations of this deploy's graph that its record of the serving release
lacks (``core.db.serving_migrations``, written by the PostSync hook's
``record_serving_migrations``). So a retry after an attempt that stopped
half way, a deploy after one that failed past ``migrate_schemas``, and one
after a rollback of the image are all judged from the release that serves.
A schema without a record (none written yet, a store provisioned since) is
judged against what it has applied.

Exit status 1 names each blocking finding and the schemas it applies to;
the sync stops and the old pods keep serving. A finding on a migration
that declares ``accepted_downtime`` is printed and does not block.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from django.core.checks import Tags
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connection, router
from django.db.migrations.executor import MigrationExecutor
from django_tenants.utils import get_public_schema_name

from core.db.migration_safety import Finding, MigrationKey, classify
from core.db.serving_migrations import (
    read_record,
    schema_names,
    use_schema,
)

type Keys = frozenset[MigrationKey]


@dataclass(frozen=True)
class Verdict:
    pending: int
    findings: list[Finding]


def check_schema(
    schema_name: str, cache: dict[tuple[bool, Keys], Verdict]
) -> tuple[int, Verdict]:
    """How many applied migrations the serving release lacks, and the
    deploy's pending count and findings, for one schema.

    A migration of this graph the schema has applied but its record of the
    serving release lacks is left out of the applied set, so the plan is
    judged from the release that serves. Tenant schemas usually share one
    serving set, so the result is cached per (public?, serving set) — the
    router's verdict depends only on which of the two it is.
    """
    use_schema(connection, schema_name)
    record = read_record(connection)
    executor = MigrationExecutor(connection)
    graph = executor.loader.graph
    applied = executor.loader.applied_migrations
    if record is not None:
        not_serving = {
            key for key in applied if key in graph.nodes and key not in record
        }
        # The executor plans and builds its state from this attribute alone.
        executor.loader.applied_migrations = {
            key: migration
            for key, migration in applied.items()
            if key not in not_serving
        }
    serving = frozenset(executor.loader.applied_migrations)
    key = (schema_name == get_public_schema_name(), serving)
    if key not in cache:
        # commands/migrate.py: no targets means every leaf node.
        plan = executor.migration_plan(graph.leaf_nodes())
        findings: list[Finding] = []
        if plan:
            findings = classify(
                [migration for migration, _backwards in plan],
                # executor.py: the state ``migrate`` itself starts from.
                executor._create_project_state(with_applied_migrations=True),
                allow=lambda app_label, **hints: router.allow_migrate(
                    connection.alias, app_label, **hints
                ),
                applied=serving,
                max_length=connection.ops.max_name_length(),
            )
        cache[key] = Verdict(pending=len(plan), findings=findings)
    return len(applied) - len(serving), cache[key]


class Command(BaseCommand):
    help = (
        "Fail when a pending migration removes, renames or tightens a "
        "table or column the serving release still uses."
    )

    def handle(self, *args, **options):
        # The database-tagged system checks (``emails.checks``: a store that
        # would lose its mail on the selected transport) stop the deploy
        # here too, by the same exit status.
        # Only those: ``execute`` already ran the rest.
        self.check(databases=[DEFAULT_DB_ALIAS], tags=[Tags.database])
        cache: dict[tuple[bool, Keys], Verdict] = {}
        by_finding: dict[Finding, list[str]] = defaultdict(list)
        try:
            for schema_name in schema_names(connection):
                not_serving, verdict = check_schema(schema_name, cache)
                line = f"{schema_name}: {verdict.pending} pending"
                if not_serving:
                    line += (
                        f", {not_serving} applied that the serving release "
                        "does not have"
                    )
                self.stdout.write(line)
                for finding in verdict.findings:
                    by_finding[finding].append(schema_name)
        finally:
            connection.set_schema_to_public()

        blocking = 0
        for finding, schemas in by_finding.items():
            app_label, name = finding.migration
            if finding.blocking:
                blocking += 1
                self.stderr.write(
                    f"BLOCK {app_label}.{name}: {finding.operation}\n"
                    f"      {finding.reason}\n"
                    f"      schemas: {', '.join(schemas)}"
                )
            else:
                self.stdout.write(
                    f"ACCEPTED {app_label}.{name}: {finding.operation}\n"
                    f"      {finding.reason}\n"
                    f"      accepted_downtime: {finding.accepted_downtime}\n"
                    f"      schemas: {', '.join(schemas)}"
                )
        if blocking:
            raise CommandError(
                f"{blocking} pending migration operation(s) would break the "
                "release still serving. Split them across two releases "
                "(docs/migrations.md), or deploy the intermediate release "
                "first if this deploy skips one."
            )
        self.stdout.write(self.style.SUCCESS("migration preflight: safe"))
