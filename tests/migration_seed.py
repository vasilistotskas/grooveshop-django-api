"""Keep every test database holding exactly the rows its migrations seed.

Data migrations seed rows the code relies on — countries and regions,
shipping providers and their rates, pay ways, VAT rates, loyalty tiers
and ``django-extra-settings``' defaults. Those rows are
part of each xdist worker's freshly migrated test database, but a
transactional test (``django_db(transaction=True)`` or a Django
``TransactionTestCase``) ends with ``flush``, which truncates every
table. Django's own runner hides that by running transactional tests
last (``pytest-django`` reorders the same way), but under
``--dist loadfile`` a file is dispatched whole, so a file that mixes
both kinds flushes its worker mid-session and every later test on that
worker ran against an empty seed.

The suite used to answer that with per-test fixtures that re-created a
hand-copied subset of the seed before EVERY database test. Those writes
ran inside the test's own rolled-back transaction, so once a worker had
been flushed, every later test re-seeded ~270 rows only to discard
them: measured on ``tests/integration/order``, 0.8 s of the average
test's setup, over half the lane's worker time. Pay ways, VAT rates and
loyalty tiers were never restored at all, and the
hand copy of the shipping seed had drifted from its migration.

This module restores the seed where it is lost instead, once, committed:

* when ``migrate`` has built a test database (a non-empty ``plan``),
  every non-empty table is copied into the ``SNAPSHOT_SCHEMA`` schema.
  On a reused database that already holds a snapshot, ``pre_migrate``
  first restores it, so rows an interrupted run committed are not
  copied into the new one;
* at the end of a transactional test, in place of Django's ``flush``
  (``TransactionTestCase._fixture_teardown``): every table that holds
  rows is emptied and the snapshot copied back;
* after a ``flush`` a test calls itself, and when ``migrate`` had nothing
  to apply (``--reuse-db`` found the database already built, maybe after
  an interrupted run), the same restore runs from ``post_migrate``.

``flush`` itself is not run between tests because nearly all it does is
thrown away by the restore. It truncates every table, about 300 of which a
test leaves empty, and then sends ``post_migrate``, whose receivers
re-create permissions, content types and ``extra_settings``' defaults and
metadata under new primary keys, for the restore to replace with the
migrated rows: 2.8 s a test, against the 0.1 s the restore takes alone
(measured 2026-12-31). Because of the restore every primary key a
migration created is the same in every test.

Three ``TransactionTestCase`` options ask ``flush`` for what this does not
do, and the suite refuses them at collection (``tests/conftest.py``):
``available_apps`` and ``serialized_rollback`` choose the tables to reset
and the rows to put back, and ``reset_sequences`` restarts the sequences
under the primary keys the restore puts back.
"""

from __future__ import annotations

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connections, transaction
from django.db.models.signals import post_migrate, pre_migrate
from django.test import TransactionTestCase
from django_tenants.utils import get_public_schema_name, schema_context

SNAPSHOT_SCHEMA = "test_migration_seed"


def _quote(connection, name: str) -> str:
    return connection.ops.quote_name(name)


def _django_tables(connection) -> list[str]:
    # The same set ``flush`` truncates (``django.core.management.sql``).
    return connection.introspection.django_table_names(
        only_existing=True, include_views=False
    )


def _snapshot_tables(connection) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = %s",
            [SNAPSHOT_SCHEMA],
        )
        return [row[0] for row in cursor.fetchall()]


def take_snapshot(connection) -> None:
    """Copy every table that holds rows into ``SNAPSHOT_SCHEMA``."""
    schema = _quote(connection, SNAPSHOT_SCHEMA)
    with transaction.atomic(using=connection.alias):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            cursor.execute(f"CREATE SCHEMA {schema}")
            for table in _django_tables(connection):
                quoted = _quote(connection, table)
                cursor.execute(f"SELECT EXISTS (SELECT 1 FROM {quoted})")
                if cursor.fetchone()[0]:
                    cursor.execute(
                        f"CREATE TABLE {schema}.{quoted} AS TABLE {quoted}"
                    )


def restore_snapshot(connection) -> None:
    """Leave the database holding the snapshot's rows and no others."""
    seeded = _snapshot_tables(connection)
    if not seeded:
        raise RuntimeError(
            f"The test database has no {SNAPSHOT_SCHEMA!r} schema: it was "
            "built before tests/migration_seed.py existed. Rebuild it "
            "once with `pytest --create-db`."
        )
    tables = _django_tables(connection)
    schema = _quote(connection, SNAPSHOT_SCHEMA)
    with transaction.atomic(using=connection.alias):
        with connection.cursor() as cursor:
            # Waits, as ``TRUNCATE`` would, for every transaction open on
            # another connection, one that has only read so far included:
            # what it writes would be invisible to the look below, or come
            # after it, and land in the next test.
            cursor.execute(
                "LOCK TABLE "
                + ", ".join(_quote(connection, t) for t in tables)
                + " IN ACCESS EXCLUSIVE MODE"
            )
            # Only the tables that hold rows: a ``TRUNCATE`` of the empty
            # ones gives each of them new files all the same. ``DELETE``
            # because ``TRUNCATE`` refuses a table without every table
            # that references it.
            cursor.execute(
                " UNION ALL ".join(
                    f"SELECT %s WHERE EXISTS (SELECT 1 FROM "
                    f"{_quote(connection, t)})"
                    for t in tables
                ),
                tables,
            )
            used = [row[0] for row in cursor.fetchall()]
            # Foreign keys are DEFERRABLE INITIALLY DEFERRED and none
            # cascades in the database, so neither the order of the
            # deletes nor of the inserts matters inside one transaction.
            for table in used:
                cursor.execute(f"DELETE FROM {_quote(connection, table)}")
            for table in seeded:
                quoted = _quote(connection, table)
                cursor.execute(
                    f"INSERT INTO {quoted} SELECT * FROM {schema}.{quoted}"
                )
    # ``ContentType``'s cache may hold rows a test made and this removed.
    ContentType.objects.clear_cache()


def _restore_instead_of_flush(test_case: TransactionTestCase) -> None:
    # The seed is the public schema's, wherever the test left the connection.
    with schema_context(get_public_schema_name()):
        for alias in test_case._databases_names(include_mirrors=False):
            restore_snapshot(connections[alias])


def _on_post_migrate(sender, using, plan=None, **kwargs) -> None:
    connection = connections[using]
    # django-tenants' ``migrate`` goes on to migrate every tenant schema
    # (the seeded ``webside`` one included) with the search_path on it,
    # and sends this signal there too. The snapshot is only ever of — and
    # restored into — the schema this suite runs in.
    if connection.schema_name != get_public_schema_name():
        return
    if plan:
        take_snapshot(connection)
    else:
        restore_snapshot(connection)


def _on_pre_migrate(sender, using, plan=None, **kwargs) -> None:
    connection = connections[using]
    if connection.schema_name != get_public_schema_name() or not plan:
        return
    # New migrations are about to run on a reused database: put it back
    # in its migrated state first, or the snapshot taken after them would
    # capture whatever an interrupted run left committed. A database
    # built from nothing has no snapshot yet and nothing to clean.
    if _snapshot_tables(connection):
        restore_snapshot(connection)


def connect() -> None:
    """Restore the seed when a transactional test ends, and after every
    other ``post_migrate`` receiver.

    ``post_migrate`` is sent once per app, in ``INSTALLED_APPS`` order;
    receiving it for the last app only, and connecting after every
    ``AppConfig.ready()`` has connected its own, puts this receiver
    last.
    """
    with_models = [
        config
        for config in apps.get_app_configs()
        if config.models_module is not None
    ]
    # ``pre_migrate`` is sent for every app before any migration runs,
    # so the first app is as good as any.
    pre_migrate.connect(
        _on_pre_migrate, sender=with_models[0], dispatch_uid=__name__
    )
    post_migrate.connect(
        _on_post_migrate, sender=with_models[-1], dispatch_uid=__name__
    )
    TransactionTestCase._fixture_teardown = _restore_instead_of_flush
