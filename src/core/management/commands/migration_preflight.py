"""Refuse a deploy whose pending migrations break the release still serving.

Runs as step 0 of the Argo CD PreSync hook, before ``migrate_schemas``,
and in CI after migrating a database to the base commit. Every schema
``migrate_schemas`` would touch is checked — ``public`` and every tenant
row, active or not — against the serving release's migrations: those
applied to it, less the ones a deploy that has not finished applied
(below). The rules are in ``src/core/db/migration_safety.py`` and
``docs/migrations.md``.

Exit status 1 names each blocking finding and the schemas it applies to;
the sync stops, nothing is written and the old pods keep serving. A finding
on a migration that declares ``accepted_downtime`` is printed and does not
block.

When it lets a deploy start, it records in each schema the migrations that
deploy applies there (``DeployRecord``). A deploy is finished once every
schema holds all of its record, and until then no pod of it serves: a
retry after an attempt that stopped half way (a lock timeout, the Job's
``backoffLimit``), or the next commit after a deploy that never finished,
is judged against the release before it, in every schema, as the first
attempt was. A schema with no record (a store provisioned since) is judged
against what it holds.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass

from django.apps.registry import Apps
from django.core.checks import Tags
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connection, models, router, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django_tenants.utils import get_public_schema_name, get_tenant_model

from core.db.migration_safety import Finding, MigrationKey, classify

type Keys = frozenset[MigrationKey]


class PlannedMigration(models.Model):
    """One migration the deploy the preflight last let start applies to this
    schema. A table of its own in each schema, kept out of the migration
    state as ``django_migrations`` is (``MigrationRecorder``), so a schema
    dropped with its store takes its record along."""

    app = models.CharField(max_length=255)
    name = models.CharField(max_length=255)

    class Meta:
        apps = Apps()
        app_label = "migration_preflight"
        db_table = "migration_preflight_planned"

    def __str__(self) -> str:
        return f"{self.app}.{self.name}"


def _in_schema(schema_name: str) -> None:
    # The search path is the schema alone, as django-tenants'
    # ``run_migrations`` sets it while it ensures the recorder table: a
    # schema without the table reads as having none, not ``public``'s.
    connection.set_schema(schema_name, include_public=False)


def _has_record_table() -> bool:
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
    return PlannedMigration._meta.db_table in tables


def recorded_plan(schema_name: str) -> Keys:
    """The migrations the last deploy the preflight let start applies to
    ``schema_name``; empty without a record."""
    _in_schema(schema_name)
    if not _has_record_table():
        return frozenset()
    return frozenset(
        PlannedMigration.objects.using(connection.alias).values_list(
            "app", "name"
        )
    )


def _record_plan(schema_name: str, plan: Keys) -> None:
    _in_schema(schema_name)
    if not _has_record_table():
        if not plan:
            return  # no record and an empty one read the same
        with connection.schema_editor() as editor:
            editor.create_model(PlannedMigration)
    rows = PlannedMigration.objects.using(connection.alias)
    rows.all().delete()
    rows.bulk_create(
        PlannedMigration(app=app, name=name) for app, name in sorted(plan)
    )


def unfinished(
    applied: Mapping[str, Keys], recorded: Mapping[str, Keys]
) -> Mapping[str, Keys]:
    """Per schema, the migrations no serving pod has: the record of a deploy
    that has not finished, or nothing when the last one did.

    ``migrate_schemas`` migrates the schemas one after another and the pods
    roll only once the hook passed, so a schema that took the whole record
    still serves the release before it while another schema has not.
    """
    if all(plan <= applied[schema] for schema, plan in recorded.items()):
        return {}
    return recorded


@dataclass(frozen=True)
class Verdict:
    plan: Keys
    findings: list[Finding]


def check_schema(
    schema_name: str,
    not_serving: Keys,
    cache: dict[tuple[bool, Keys], Verdict],
) -> Verdict:
    """The deploy's plan and its findings for one schema.

    ``not_serving`` is the record of a deploy that has not finished: what an
    attempt of it applied here is left out of the serving set, and the plan
    is judged from the rest, so the retry gets the first attempt's verdict. Tenant schemas usually share one applied set,
    so the result is cached per (public?, serving set) — the router's
    verdict depends only on which of the two it is.
    """
    _in_schema(schema_name)
    executor = MigrationExecutor(connection)
    serving = {
        key: migration
        for key, migration in executor.loader.applied_migrations.items()
        if key not in not_serving
    }
    # The executor plans and builds its state from this attribute alone.
    executor.loader.applied_migrations = serving
    applied = frozenset(serving)
    key = (schema_name == get_public_schema_name(), applied)
    if key not in cache:
        # commands/migrate.py: no targets means every leaf node.
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        findings: list[Finding] = []
        if plan:
            findings = classify(
                [migration for migration, _backwards in plan],
                # executor.py: the state ``migrate`` itself starts from.
                executor._create_project_state(with_applied_migrations=True),
                allow=lambda app_label, **hints: router.allow_migrate(
                    connection.alias, app_label, **hints
                ),
                applied=applied,
                max_length=connection.ops.max_name_length(),
            )
        cache[key] = Verdict(
            frozenset(
                (migration.app_label, migration.name)
                for migration, _backwards in plan
            ),
            findings,
        )
    return cache[key]


def schema_names() -> list[str]:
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
        tenant_model.objects.exclude(schema_name=public)
        .order_by("schema_name")
        .values_list("schema_name", flat=True)
    )
    return [public, *tenants]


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
        plans: dict[str, Keys] = {}
        try:
            names = schema_names()
            applied: dict[str, Keys] = {}
            recorded: dict[str, Keys] = {}
            for schema_name in names:
                _in_schema(schema_name)
                applied[schema_name] = frozenset(
                    MigrationRecorder(connection).applied_migrations()
                )
                recorded[schema_name] = recorded_plan(schema_name)
            not_serving = unfinished(applied, recorded)
            for schema_name in names:
                left_out = not_serving.get(schema_name, frozenset())
                verdict = check_schema(schema_name, left_out, cache)
                plans[schema_name] = verdict.plan
                line = f"{schema_name}: {len(verdict.plan)} pending"
                if done := len(left_out & applied[schema_name]):
                    line += (
                        f", {done} applied by an attempt that did not finish"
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
        # Only now: a refused deploy runs no DDL, and its record stays the
        # one of the deploy that serves or is still unfinished.
        try:
            with transaction.atomic():
                for schema_name, plan in plans.items():
                    _record_plan(schema_name, plan)
        finally:
            connection.set_schema_to_public()
        self.stdout.write(self.style.SUCCESS("migration preflight: safe"))
