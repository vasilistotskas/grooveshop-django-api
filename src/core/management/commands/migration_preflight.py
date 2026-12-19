"""Refuse a deploy whose pending migrations break the release still serving.

Runs as step 0 of the Argo CD PreSync hook, before ``migrate_schemas``,
and in CI after migrating a database to the base commit. Every schema
``migrate_schemas`` would touch is checked — ``public`` and every tenant
row, active or not — against the serving release's migrations, and nothing
is written. The rules are in ``src/core/db/migration_safety.py`` and
``docs/migrations.md``.

A schema's serving release is judged from its record
(``core.db.serving_migrations``): the rows of ``django_migrations``, less
the migrations this image has a file for that the record lacks, with
Django's squash rules run on the rest. The PostSync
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
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django_tenants.utils import get_public_schema_name

from core.db.migration_safety import Finding, classify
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
    # What the loader counts as applied for these rows, squashes included.
    serving: Keys
    findings: list[Finding]


@dataclass(frozen=True)
class SchemaVerdict:
    pending: int
    not_serving: int
    unconfirmed: int
    findings: list[Finding]


class _ServingLoader(MigrationLoader):
    """A loader that reads, of the schema's ``django_migrations``, only the
    rows in ``served``.

    The graph is built without the squash rules, then ``build_graph``'s
    replacement step (``loader.py``) runs on those rows, so Django itself
    decides from the rows of one release that may serve: a squash counts as
    applied when everything it replaces is, and its originals stand in the
    graph when only part of them is."""

    def __init__(self, connection: BaseDatabaseWrapper, served: Keys) -> None:
        super().__init__(connection, replace_migrations=False)
        self.applied_migrations = {
            key: row
            for key, row in self.applied_migrations.items()
            if key in served
        }
        self.replace_migrations = True
        self.replacements_progress = {}
        for key in self.replacements:
            self.replace_migration(key)
        # build_graph rewords a NodeNotFoundError for a partly applied squash
        # inline, where no caller can reach it; the error still names the
        # missing node and stops the preflight.
        self.graph.validate_consistency()
        # These rows can replace what the schema's own rows do not, so the
        # cycle check runs again on the graph they give.
        self.graph.ensure_not_cyclic()


def _served(applied: Keys, known: Keys, release: Keys | None) -> Keys:
    """The rows of one release that may serve: what the schema applied,
    less every migration this image has a file for that ``release`` lacks
    (none less without one). A row this image has no file for stays."""
    if release is None:
        return applied
    return frozenset(
        key for key in applied if key in release or key not in known
    )


def _judge(
    is_public: bool,
    executor: MigrationExecutor,
    served: Keys,
    cache: dict[tuple[bool, Keys], Verdict],
) -> Verdict:
    """The deploy's plan and findings from one release's rows. Tenant
    schemas usually share them, so the verdict is cached per (public?,
    rows): the router's verdict depends only on which of the two it is."""
    key = (is_public, served)
    if key not in cache:
        # The executor plans and builds its state from its loader alone.
        loader = _ServingLoader(connection, served)
        executor.loader = loader
        graph = loader.graph
        # commands/migrate.py: no targets means every leaf node.
        plan = executor.migration_plan(graph.leaf_nodes())
        serving = frozenset(loader.applied_migrations)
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
        cache[key] = Verdict(
            pending=len(plan), serving=serving, findings=findings
        )
    return cache[key]


def check_schema(
    schema_name: str,
    known: Keys,
    executor: MigrationExecutor,
    cache: dict[tuple[bool, Keys], Verdict],
) -> SchemaVerdict:
    """The deploy judged from the record and from every pending marker of
    one schema: the pending count and what is applied beyond the release
    from the record, the findings of all of them."""
    use_schema(connection, schema_name)
    record = read_record(connection)
    unconfirmed = read_unconfirmed(connection)
    applied = frozenset(MigrationRecorder(connection).applied_migrations())
    is_public = schema_name == get_public_schema_name()
    served = _served(applied, known, record)
    verdict = _judge(is_public, executor, served, cache)
    findings = list(verdict.findings)
    for release in unconfirmed:
        other = _judge(
            is_public, executor, _served(applied, known, release), cache
        )
        findings.extend(f for f in other.findings if f not in findings)
    return SchemaVerdict(
        pending=verdict.pending,
        not_serving=len(applied - verdict.serving),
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
        # Every migration this image has a file for, squashed ones included.
        files = MigrationLoader(None, load=False)
        files.load_disk()
        known = frozenset(files.disk_migrations)
        executor = MigrationExecutor(connection)
        by_finding: dict[Finding, list[str]] = defaultdict(list)
        try:
            for schema_name in schema_names(connection):
                verdict = check_schema(schema_name, known, executor, cache)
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
