"""``migrate`` gives up on a lock the serving release holds.

While an ``ALTER TABLE`` waits for a transaction of a pod still serving,
every later query on that table queues behind it, so a deploy that waits is
an outage of the table. ``core.db.migrate_command`` bounds each wait by
``settings.DB_MIGRATION_LOCK_TIMEOUT_MS`` (#1106).

A second session holds the lock here, as a pod would. The command applies
a migration of ``blog`` that alters ``blog_blogpost``: the test's own
transaction marks it, and every migration after it, unapplied, and puts the
rows back. Reaching the same state by reversing the schema takes over a
minute of Django's state rendering (measured 2026-12-31).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import StringIO

import psycopg
import pytest
from django.apps import apps as global_apps
from django.core.management import call_command
from django.db import OperationalError, connection, models, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from psycopg.errors import LockNotAvailable

from core.db.migrate_command import Command, bounded_lock_waits
from core.db.migration_operations import (
    AddIndexAdaptively,
    AddUniqueConstraintAdaptively,
)
from tests import migration_seed


def _lock_timeout() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SHOW lock_timeout")
        return cursor.fetchone()[0]


@contextmanager
def _a_pod_reading(table: str) -> Generator[None]:
    """Another session, in a transaction that has read ``table``."""
    with psycopg.connect(**connection.get_connection_params()) as session:
        session.execute(f"LOCK TABLE {table} IN ACCESS SHARE MODE")
        yield
        session.rollback()


@pytest.mark.django_db
class TestTheMigrateCommand:
    def test_a_lock_a_pod_holds_fails_the_migration_fast(
        self, settings, monkeypatch
    ):
        settings.DB_MIGRATION_LOCK_TIMEOUT_MS = 50
        # The suite's own restore before new migrations locks every table, so
        # it would wait for the pod in the migration's place.
        monkeypatch.setattr(
            migration_seed, "restore_snapshot", lambda connection: None
        )

        executor = MigrationExecutor(connection)
        for migration, _ in executor.migration_plan(
            [("blog", "0036_copy_seo_into_translations")]
        ):
            executor.recorder.record_unapplied(
                migration.app_label, migration.name
            )
        out = StringIO()

        with (
            _a_pod_reading("blog_blogpost"),
            pytest.raises(OperationalError) as caught,
            transaction.atomic(),
        ):
            call_command(
                Command(),
                "blog",
                "0037_remove_shared_seo_fields",
                stdout=out,
            )

        assert isinstance(caught.value.__cause__, LockNotAvailable)
        # The wait was the migration's own, not one before it started.
        assert (
            "Applying blog.0037_remove_shared_seo_fields..." in out.getvalue()
        )

    def test_its_statements_run_under_the_setting(self, settings, monkeypatch):
        settings.DB_MIGRATION_LOCK_TIMEOUT_MS = 1234
        seen = []
        monkeypatch.setattr(
            "django.core.management.commands.migrate.Command.handle",
            lambda self, *args, **options: seen.append(_lock_timeout()),
        )

        call_command(Command())

        assert seen == ["1234ms"]
        assert _lock_timeout() == "0"


@pytest.mark.django_db(transaction=True)
class TestOutsideATransaction:
    """As the PreSync job runs: the value is the session's, and the session
    goes back to a pool."""

    def test_the_session_gets_its_own_value_back(self):
        with bounded_lock_waits(connection, 1234):
            assert _lock_timeout() == "1234ms"

        assert _lock_timeout() == "0"

    def test_also_after_a_migration_that_failed(self):
        with (
            pytest.raises(OperationalError),
            _a_pod_reading("blog_blogpost"),
            bounded_lock_waits(connection, 50),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute("LOCK TABLE blog_blogpost")

        assert _lock_timeout() == "0"


#: Longer than the lock timeout the builds below run under.
_HELD_SECONDS = 0.4


def _write_until_waited_for(
    params: dict, waiter: int, holds: threading.Event
) -> None:
    """A pod's open write on ``order_order``, kept ``_HELD_SECONDS`` past the
    moment the session ``waiter`` starts to wait for it."""
    with (
        psycopg.connect(**params) as pod,
        psycopg.connect(**params, autocommit=True) as watcher,
    ):
        pod.execute("LOCK TABLE order_order IN ROW EXCLUSIVE MODE")
        holds.set()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            blocked = watcher.execute(
                "SELECT cardinality(pg_blocking_pids(%s)) > 0", [waiter]
            ).fetchone()
            if blocked == (True,):
                time.sleep(_HELD_SECONDS)
                break
            time.sleep(0.01)
        else:
            raise AssertionError("the build never waited for the pod")
        pod.rollback()


@contextmanager
def _a_pod_writing() -> Generator[None]:
    """Run the block under a lock timeout of 50 ms, beside a pod whose write
    outlasts it."""
    connection.ensure_connection()
    holds = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pod = pool.submit(
            _write_until_waited_for,
            connection.get_connection_params(),
            connection.connection.info.backend_pid,
            holds,
        )
        assert holds.wait(20)
        with bounded_lock_waits(connection, 50):
            yield
        pod.result()


def _index_is_valid(name: str) -> bool | None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT x.indisvalid FROM pg_index x "
            "JOIN pg_class i ON i.oid = x.indexrelid WHERE i.relname = %s",
            [name],
        )
        row = cursor.fetchone()
    return row and row[0]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("operation", "name"),
    [
        (
            AddIndexAdaptively(
                "order",
                models.Index(fields=["created_at"], name="probe_waits_ix"),
            ),
            "probe_waits_ix",
        ),
        (
            AddUniqueConstraintAdaptively(
                "order",
                models.UniqueConstraint(
                    fields=["uuid"],
                    condition=models.Q(uuid__isnull=False),
                    name="probe_waits_uq",
                ),
            ),
            "probe_waits_uq",
        ),
    ],
)
def test_a_concurrent_build_outwaits_a_pods_write(operation, name):
    """``CREATE INDEX CONCURRENTLY`` waits for every write open on the table,
    and a wait cut short leaves an INVALID index. It blocks no one meanwhile,
    so the bound is not for it, nor for ``DROP INDEX CONCURRENTLY``."""
    state = ProjectState.from_apps(global_apps)

    def run(step) -> None:
        with (
            _a_pod_writing(),
            connection.schema_editor(atomic=False) as editor,
        ):
            step("order", editor, state, state)
            assert _lock_timeout() == "50ms"

    try:
        run(operation.database_forwards)
        assert _index_is_valid(name) is True

        run(operation.database_backwards)
        assert _index_is_valid(name) is None
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {name}")


@pytest.mark.django_db(transaction=True)
def test_the_cleanup_of_a_failed_build_outwaits_a_pods_write():
    """The INVALID index a failed build leaves is dropped concurrently too."""
    name = "probe_cleanup_uq"
    operation = AddUniqueConstraintAdaptively(
        "order",
        models.UniqueConstraint(
            fields=["uuid"],
            condition=models.Q(uuid__isnull=False),
            name=name,
        ),
    )
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE UNIQUE INDEX {name} ON order_order (uuid)")
        try:
            with _a_pod_writing():
                operation._drop_failed_build(connection, cursor)

            assert _index_is_valid(name) is None
        finally:
            cursor.execute(f"DROP INDEX IF EXISTS {name}")


@pytest.mark.django_db
def test_inside_a_transaction_a_failed_statement_keeps_its_own_error():
    """Nothing can run in an aborted transaction, so the value is not put
    back there: it ends with the transaction."""
    with (
        pytest.raises(OperationalError) as caught,
        _a_pod_reading("blog_blogpost"),
        transaction.atomic(),
        bounded_lock_waits(connection, 50),
        connection.cursor() as cursor,
    ):
        cursor.execute("LOCK TABLE blog_blogpost")

    assert isinstance(caught.value.__cause__, LockNotAvailable)
