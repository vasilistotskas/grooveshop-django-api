"""Which migrations the releases that may serve a schema have.

A deploy migrates before its pods roll (the Argo CD PreSync hook), so what a
schema has applied is the serving release's migrations only while no deploy
is half done. An attempt that stopped after committing some migrations (a
lock timeout) or failed after ``migrate_schemas`` (a later gate of the hook)
leaves applied migrations no pod has: the release before still serves. A
hook that passed is followed by a rolling update, which can stall part way
or leave the sync unhealthy, so the new release may serve beside the old
one, or alone, without the sync ever confirming it. A rollback of the image
leaves the newer release's migrations applied while the older one serves.

So each schema keeps two records, kept out of the migration state as
``django_migrations`` is (``MigrationRecorder``), and a schema dropped with
its store takes them along:

* the record (``serving_migrations``): what the files of the release that
  serves hold of what the schema has applied. ``record_serving_migrations``
  writes it as the PostSync hook, which Argo CD runs only once the sync's
  resources are healthy, so the image that runs it is the one that serves;
  it also clears the markers below.
* the markers (``serving_migrations_unconfirmed``): one per release whose
  PreSync hook finished every migration step, with the same content for its
  files, written by ``mark_migrations_may_serve`` as the hook's last step.
  Such a release may serve until a PostSync hook confirms one.

``migration_preflight`` judges a deploy from the record, and from each
pending marker as well (``docs/migrations.md``). Both writers hold one
transaction-level advisory lock, and the preflight holds it shared, at
session level, for its whole read (``reading_lock``). While it holds the
lock no writer can commit, so every read it makes sees one state, the tables
a writer creates included, even with a snapshot per statement. Every
function takes the connection and works on the schema it is set to.
"""

from __future__ import annotations

import hashlib
import zlib
from collections import defaultdict
from collections.abc import Callable, Generator
from contextlib import contextmanager

from django.apps.registry import Apps
from django.db import DatabaseError, models, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django_tenants import utils as tenant_utils

from core.db.migration_safety import MigrationKey

type Keys = frozenset[MigrationKey]

_apps = Apps()

# The advisory lock's key: a stable number of this module's own.
LOCK_KEY = zlib.crc32(b"serving_migrations")


def hold_lock(connection: BaseDatabaseWrapper) -> None:
    """Hold the lock alone until the transaction ends: a writer's."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])


@contextmanager
def reading_lock(connection: BaseDatabaseWrapper) -> Generator[None]:
    """Hold the lock shared, at session level, for the block: no
    transaction is open while it is held, so no idle-in-transaction timeout
    can end it. Session-level and transaction-level requests for one key
    block each other (PostgreSQL, "Advisory Locks", 13.3.5): it waits for a
    writer's open transaction, and a writer's ``pg_advisory_xact_lock``
    waits for it. A session never waits on its own locks, so a writer in the
    same session still runs."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock_shared(%s)", [LOCK_KEY])
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock_shared(%s)", [LOCK_KEY])


class ServingMigration(models.Model):
    """One migration the release that serves this schema has applied."""

    app = models.CharField(max_length=255)
    name = models.CharField(max_length=255)

    class Meta:
        apps = _apps
        app_label = "serving_migrations"
        db_table = "serving_migrations"
        constraints = [
            models.UniqueConstraint(
                fields=["app", "name"], name="serving_migrations_unique"
            )
        ]

    def __str__(self) -> str:
        return f"{self.app}.{self.name}"


class UnconfirmedMigration(models.Model):
    """One migration of a release that may serve this schema: its PreSync
    hook finished, and no PostSync hook has confirmed a release since."""

    # The SHA-256 of the release's sorted keys, so marking the same release
    # twice writes one marker.
    release = models.CharField(max_length=64)
    app = models.CharField(max_length=255)
    name = models.CharField(max_length=255)

    class Meta:
        apps = _apps
        app_label = "serving_migrations"
        db_table = "serving_migrations_unconfirmed"
        constraints = [
            models.UniqueConstraint(
                fields=["release", "app", "name"],
                name="serving_migrations_unconfirmed_unique",
            )
        ]

    def __str__(self) -> str:
        return f"{self.release[:12]} {self.app}.{self.name}"


def schema_names(connection: BaseDatabaseWrapper) -> list[str]:
    """``public`` first, then every tenant row — ``migrate_schemas``'s set."""
    public = tenant_utils.get_public_schema_name()
    connection.set_schema_to_public()
    tenant_model = tenant_utils.get_tenant_model()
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


def migration_files() -> Keys:
    """Every migration this image has a file for, squashes and the
    originals they replace alike. Read from the files alone: no graph is
    built, so no dependency on a file since deleted can stop it."""
    files = MigrationLoader(None, load=False)
    files.load_disk()
    return frozenset(files.disk_migrations)


def release_keys(connection: BaseDatabaseWrapper) -> Keys:
    """What this image has migration files for of the migrations the schema
    the connection is set to has applied, as ``django_migrations`` lists
    them. A squash's originals stay named as their rows are, so a later
    image that squashes them reads them as its squash, by Django's own
    rules (``migration_preflight``)."""
    applied = MigrationRecorder(connection).applied_migrations()
    return frozenset(applied) & migration_files()


def _has_table(
    connection: BaseDatabaseWrapper, model: type[models.Model]
) -> bool:
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
    return model._meta.db_table in tables


def _ensure_table(
    connection: BaseDatabaseWrapper, model: type[models.Model]
) -> None:
    if not _has_table(connection, model):
        with connection.schema_editor() as editor:
            editor.create_model(model)


def read_serving(
    connection: BaseDatabaseWrapper,
) -> tuple[Keys | None, list[Keys]]:
    """The record (``None`` when the schema has none) and every pending
    marker, in a stable order.

    The preflight reads under ``reading_lock``: while it holds the lock no
    writer can commit, so the table checks and the rows below see one state,
    a writer's tables included, though each statement takes a snapshot of
    its own. The rows are read in one statement all the same."""
    has_record = _has_table(connection, ServingMigration)
    has_markers = _has_table(connection, UnconfirmedMigration)
    record_rows = ServingMigration.objects.using(connection.alias).values_list(
        models.Value(None, output_field=models.CharField()), "app", "name"
    )
    marker_rows = UnconfirmedMigration.objects.using(
        connection.alias
    ).values_list("release", "app", "name")
    if has_record and has_markers:
        rows = list(record_rows.union(marker_rows, all=True))
    elif has_record:
        rows = list(record_rows)
    elif has_markers:
        rows = list(marker_rows)
    else:
        rows = []
    record: set[MigrationKey] = set()
    releases: dict[str, set[MigrationKey]] = defaultdict(set)
    for release, app, name in rows:
        if release is None:
            record.add((app, name))
        else:
            releases[release].add((app, name))
    return (
        frozenset(record) if has_record else None,
        [frozenset(releases[release]) for release in sorted(releases)],
    )


def write_record(connection: BaseDatabaseWrapper, keys: Keys) -> None:
    """Make ``keys`` the record, replacing the one before, and clear every
    marker: the release that serves is confirmed."""
    _ensure_table(connection, ServingMigration)
    rows = ServingMigration.objects.using(connection.alias)
    rows.all().delete()
    rows.bulk_create(
        ServingMigration(app=app, name=name) for app, name in sorted(keys)
    )
    if _has_table(connection, UnconfirmedMigration):
        UnconfirmedMigration.objects.using(connection.alias).all().delete()


def write_unconfirmed(connection: BaseDatabaseWrapper, keys: Keys) -> None:
    """Add the marker of a release whose migration files name ``keys`` of
    what the schema has applied, unless it is pending already."""
    _ensure_table(connection, UnconfirmedMigration)
    release = hashlib.sha256(
        "\n".join(f"{app}.{name}" for app, name in sorted(keys)).encode()
    ).hexdigest()
    rows = UnconfirmedMigration.objects.using(connection.alias)
    if rows.filter(release=release).exists():
        return
    rows.bulk_create(
        UnconfirmedMigration(release=release, app=app, name=name)
        for app, name in sorted(keys)
    )


def write_every_schema(
    connection: BaseDatabaseWrapper,
    write: Callable[[BaseDatabaseWrapper, Keys], None],
) -> list[tuple[str, int | None]]:
    """``write`` this image's keys in every schema, in one transaction
    under the advisory lock. Returns each schema with the number of keys
    written, or ``None`` for one whose store was deleted after the tenant
    rows were read.

    ``destroy_tenant`` drops a store's schema under locks of its own, so a
    schema can go at any point of its write. Each schema is written in a
    savepoint: one that fails and is gone afterwards is skipped, with only
    its own work undone; a failure in a schema that still exists stops the
    whole write."""
    written: list[tuple[str, int | None]] = []
    try:
        with transaction.atomic(using=connection.alias):
            hold_lock(connection)
            for schema_name in schema_names(connection):
                try:
                    with transaction.atomic(using=connection.alias):
                        use_schema(connection, schema_name)
                        keys = release_keys(connection)
                        write(connection, keys)
                except DatabaseError:
                    if tenant_utils.schema_exists(
                        schema_name, connection.alias
                    ):
                        raise
                    written.append((schema_name, None))
                    continue
                written.append((schema_name, len(keys)))
    finally:
        connection.set_schema_to_public()
    return written
