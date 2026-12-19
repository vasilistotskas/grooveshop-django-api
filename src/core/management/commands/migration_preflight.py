"""Refuse a deploy whose pending migrations break the release still serving.

Runs as step 0 of the Argo CD PreSync hook, before ``migrate_schemas``,
and in CI after migrating a database to the base commit. Every schema
``migrate_schemas`` would touch is checked — ``public`` and every tenant
row, active or not — against the serving release's migrations, and nothing
is written. The rules are in ``src/core/db/migration_safety.py`` and
``docs/migrations.md``.

A schema's serving release is judged from its record
(``core.db.serving_migrations``): what the schema has applied, less the
migrations of this deploy's graph that the record lacks. The PostSync
hook's ``record_serving_migrations`` writes it, so a retry after an attempt
that stopped half way, and a deploy after one that failed before its
rollout, are judged from the release that serves. A release whose PreSync
hook finished may serve beside it, or instead of it, until a PostSync hook
confirms one (a stalled rollout, an unhealthy sync, a rollback whose
PostSync failed): ``mark_migrations_may_serve`` left a marker for each, and
the deploy is judged from every marker as well, blocking on the findings of
all of them. A schema without a record (none written yet, a store
provisioned since) is judged against what it has applied.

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
from django.db.migrations import Migration
from django.db.migrations.executor import MigrationExecutor
from django_tenants.utils import get_public_schema_name

from core.db.migration_safety import Finding, MigrationKey, classify
from core.db.serving_migrations import (
    Keys,
    read_record,
    read_unconfirmed,
    schema_names,
    use_schema,
)


@dataclass(frozen=True)
class Verdict:
    pending: int
    findings: list[Finding]


@dataclass(frozen=True)
class SchemaVerdict:
    pending: int
    not_serving: int
    unconfirmed: int
    findings: list[Finding]


def _judge(
    is_public: bool,
    executor: MigrationExecutor,
    applied: dict[MigrationKey, Migration],
    release: Keys | None,
    cache: dict[tuple[bool, Keys], Verdict],
) -> tuple[Keys, Verdict]:
    """The deploy's plan and findings from one release that may serve:
    what is applied, less what this graph has that ``release`` lacks
    (nothing less without one). Tenant schemas usually share one serving
    set, so the verdict is cached per (public?, serving set): the router's
    verdict depends only on which of the two it is."""
    graph = executor.loader.graph
    # The executor plans and builds its state from this attribute alone.
    executor.loader.applied_migrations = (
        dict(applied)
        if release is None
        else {
            key: migration
            for key, migration in applied.items()
            if key not in graph.nodes or key in release
        }
    )
    serving = frozenset(executor.loader.applied_migrations)
    key = (is_public, serving)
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
    return serving, cache[key]


def check_schema(
    schema_name: str, cache: dict[tuple[bool, Keys], Verdict]
) -> SchemaVerdict:
    """The deploy judged from the record and from every pending marker of
    one schema: the pending count and what is applied beyond the release
    from the record, the findings of all of them."""
    use_schema(connection, schema_name)
    record = read_record(connection)
    unconfirmed = read_unconfirmed(connection)
    executor = MigrationExecutor(connection)
    applied = dict(executor.loader.applied_migrations)
    is_public = schema_name == get_public_schema_name()
    serving, verdict = _judge(is_public, executor, applied, record, cache)
    findings = list(verdict.findings)
    for release in unconfirmed:
        _serving, other = _judge(is_public, executor, applied, release, cache)
        findings.extend(f for f in other.findings if f not in findings)
    return SchemaVerdict(
        pending=verdict.pending,
        not_serving=len(applied) - len(serving),
        unconfirmed=len(unconfirmed),
        findings=findings,
    )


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
                verdict = check_schema(schema_name, cache)
                line = f"{schema_name}: {verdict.pending} pending"
                if verdict.not_serving:
                    line += (
                        f", {verdict.not_serving} applied that the serving "
                        "release does not have"
                    )
                if verdict.unconfirmed:
                    line += (
                        f"; judged too from {verdict.unconfirmed} release(s) "
                        "that may serve, unconfirmed"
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
