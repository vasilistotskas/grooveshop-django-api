"""Migration operations shared across apps.

**This module is imported by migrations, so it is append-only in spirit.**
Historical migrations must keep working forever, which means nothing here
may change meaning or be deleted — only added to. That is the same
reasoning behind the rule elsewhere in this repo that a migration should
not import app code (see ``shipping/migrations/0004_seed_provider_metadata``):
app code moves, and a migration that imported it breaks on replay. An
operation is the one thing that has to be shared rather than copied,
because duplicating the logic below into every migration that needs it is
how the copies drift apart.

``AddIndexAdaptively`` was extracted from
``order/migrations/0053_order_metadata_gin_indexes``, where it was written
and verified against real tenant schemas first.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager

from django.db import IntegrityError
from django.db.migrations.operations.base import Operation
from django.db.migrations.operations.models import AddConstraint, AddIndex
from django.db.models import Count, Min, UniqueConstraint

logger = logging.getLogger(__name__)


class AddIndexAdaptively(Operation):
    """Add an index, choosing CONCURRENTLY based on the caller's context.

    ``AddIndexConcurrently`` cannot be used in this project. It refuses to
    run when ``connection.in_atomic_block`` is true, and that flag
    reports the CALLER's transaction, not the migration's own ``atomic``
    attribute. ``Tenant.save()`` has ``auto_create_schema = True`` and
    replays the whole migration history INLINE, so the platform admin's
    add form (which Django wraps in ``transaction.atomic``) and
    ``tests_mt``'s ``get_or_create`` both run migrations inside a
    transaction and would hard-fail.

    So the build adapts, which is also what each caller actually wants:

    * **inside a transaction** — tenant provisioning against a brand-new,
      empty schema, where a plain ``CREATE INDEX`` is instant and its
      lock uncontended;
    * **outside one** — the Argo CD PreSync ``migrate_schemas`` job,
      running against tenants that hold real rows while the OLD pods are
      still serving. There ``CONCURRENTLY`` earns its two table scans,
      because a plain build takes a SHARE lock that blocks every INSERT
      and UPDATE for its duration.

    ``statement_timeout`` is lifted for the build: the connection carries
    ``-c statement_timeout=30000``, a concurrent build is a single
    statement that also waits out every open snapshot on the table, and
    being cancelled is precisely what leaves an INVALID index behind.
    ``lock_timeout``, which the migrate command sets for every statement, is
    lifted for a concurrent build for the same reason: PostgreSQL applies it
    to those waits too, and nothing queues behind them, because the lock the
    build holds blocks no read and no write.

    Resumable by construction — ``IF NOT EXISTS`` makes a re-run a no-op,
    and because ``IF NOT EXISTS`` happily skips an index that exists but
    is INVALID (the residue of a cancelled concurrent build, which
    Postgres never repairs and no query will use), any such leftover is
    dropped first.

    The statement is Django's own (``Index.create_sql``), so the index is the
    one the model describes, whatever parts it has: order, condition,
    ``INCLUDE``, operator classes, method, expressions.

    The migration using this MUST set ``atomic = False``, or the
    non-transactional branch can never be taken.
    """

    reduces_to_sql = False
    reversible = True

    def __init__(self, model_name: str, index):
        self.model_name = model_name
        self.index = index

    # -- state -------------------------------------------------------
    def state_forwards(self, app_label, state):
        AddIndex(self.model_name, self.index).state_forwards(app_label, state)

    # -- database ----------------------------------------------------
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        connection = schema_editor.connection
        model = to_state.apps.get_model(app_label, self.model_name)
        # Raw SQL bypasses the router, so the check Django's own
        # operations do has to be made explicitly. Without it this tried
        # to index a TENANT app's table while migrating the public
        # schema, where that table does not exist.
        if not self.allow_migrate_model(connection.alias, model):
            return

        if connection.vendor != "postgresql":
            AddIndex(self.model_name, self.index).database_forwards(
                app_label, schema_editor, from_state, to_state
            )
            return

        name = self.index.name
        sql = _adaptive_build(
            connection,
            name,
            self.index.create_sql(model, schema_editor),
            create="CREATE INDEX ",
        )

        with connection.cursor() as cursor:
            previous = _lift_statement_timeout(cursor)
            try:
                _drop_if_invalid(cursor, name)
                with _patient_unless_in_transaction(connection, cursor):
                    cursor.execute(sql)
            finally:
                _restore_statement_timeout(cursor, previous)

    def database_backwards(
        self, app_label, schema_editor, from_state, to_state
    ):
        connection = schema_editor.connection
        model = from_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(connection.alias, model):
            return

        if connection.vendor != "postgresql":
            # ``AddIndex.database_backwards``, mirroring the
            # ``AddIndex.database_forwards`` delegation above. NOT
            # ``RemoveIndex.database_backwards``, which is what stood
            # here: reversing a REMOVAL means adding, so that method
            # calls ``schema_editor.add_index()`` — the reverse of this
            # operation would have created the index it is supposed to
            # drop, and failed on a duplicate name where it already
            # existed.
            AddIndex(self.model_name, self.index).database_backwards(
                app_label, schema_editor, from_state, to_state
            )
            return

        concurrently = "" if connection.in_atomic_block else "CONCURRENTLY"
        with connection.cursor() as cursor:
            previous = _lift_statement_timeout(cursor)
            try:
                with _patient_unless_in_transaction(connection, cursor):
                    cursor.execute(
                        f"DROP INDEX {concurrently} IF EXISTS "
                        f'"{self.index.name}"'
                    )
            finally:
                _restore_statement_timeout(cursor, previous)

    # -- reporting ---------------------------------------------------
    def describe(self):
        return (
            f"Create index {self.index.name} on {self.model_name} "
            f"(concurrently when not already in a transaction)"
        )

    @property
    def migration_name_fragment(self):
        return f"{self.model_name.lower()}_{self.index.name.lower()}"


def _adaptive_build(connection, name: str, statement, *, create: str) -> str:
    """Django's own *statement* for the index *name*, with ``IF NOT EXISTS``,
    and ``CONCURRENTLY`` when no transaction is open. Only the words after
    *create* are added, so no part of the index can be left out. Refuses a
    statement that does not begin with *create*."""
    sql = str(statement)
    if not sql.startswith(create):
        raise ValueError(
            f"{name}: expected Django to build a {create.strip()} statement; "
            f"got {sql!r}"
        )
    concurrently = "" if connection.in_atomic_block else "CONCURRENTLY "
    return f"{create}{concurrently}IF NOT EXISTS {sql.removeprefix(create)}"


def _lift_statement_timeout(cursor) -> str:
    cursor.execute("SHOW statement_timeout")
    previous = cursor.fetchone()[0]
    cursor.execute("SET statement_timeout = 0")
    return previous


def _restore_statement_timeout(cursor, previous: str) -> None:
    cursor.execute("SET statement_timeout = %s", [previous])


@contextmanager
def _patient_unless_in_transaction(connection, cursor) -> Generator[None]:
    """No ``lock_timeout`` for a ``CONCURRENTLY`` statement.

    Inside a transaction the statement is the plain one, whose lock does make
    other queries queue, so the timeout stays.
    """
    if connection.in_atomic_block:
        yield
        return
    cursor.execute("SHOW lock_timeout")
    previous = cursor.fetchone()[0]
    cursor.execute("SET lock_timeout = 0")
    try:
        yield
    finally:
        cursor.execute("SET lock_timeout = %s", [previous])


def _drop_if_invalid(cursor, index_name: str) -> None:
    """Remove a leftover INVALID index so ``IF NOT EXISTS`` can rebuild.

    A cancelled ``CREATE INDEX CONCURRENTLY`` leaves the index in place
    marked ``indisvalid = false``. Postgres never finishes it, no query
    uses it, and it still costs writes — but it occupies the name.
    """
    cursor.execute(
        """
        SELECT 1
        FROM pg_index x
        JOIN pg_class i ON i.oid = x.indexrelid
        JOIN pg_namespace n ON n.oid = i.relnamespace
        WHERE i.relname = %s
          AND n.nspname = current_schema()
          AND NOT x.indisvalid
        """,
        [index_name],
    )
    if cursor.fetchone():
        cursor.execute(f'DROP INDEX IF EXISTS "{index_name}"')


class BackfillNullStringsToEmpty(Operation):
    """Rewrite NULL to ``''`` on string columns, in bounded batches.

    A string column that allows NULL has two spellings for "no value"
    (Django's own field docs say to avoid it, and ruff's ``DJ001`` flags
    it). Removing the NULL spelling is a **two-release** change under the
    Argo CD PreSync hook, because migrations land before the new image:
    the ALTER would run while pods that still write NULL are serving. So
    the first release stops producing NULL and backfills what is there —
    this operation — and only the second may add the constraint.

    **State-free on purpose.** It changes no field, so it emits no
    ``AlterField`` into the migration state; the model still declares
    ``null=True`` at this point, and that is exactly right.

    Written as a pk-range walk rather than the usual
    ``WHERE ctid IN (SELECT … LIMIT n)`` loop. That idiom re-scans from
    the top on every batch, traversing every row it already fixed, which
    is quadratic on the one table here that actually grows (search
    analytics). Walking the primary key uses its index, touches each row
    once, and bounds how many rows any single statement locks — which is
    what matters when the store is still serving on the old pods.

    ``COALESCE`` per column, so a row that is NULL in one column and
    already populated in another keeps the populated one.

    The migration using this MUST set ``atomic = False``: one transaction
    around every batch would hold every row lock to the end and defeat
    the batching. Tenant PROVISIONING is the exception that proves it —
    ``Tenant.save()`` replays the history inline inside a transaction, so
    the batching degenerates to one transaction there. Harmless, because
    the schema is new and the walk returns on the first ``MIN(pk)``.

    Backwards is a deliberate **no-op** — unapplyable rather than truly
    reversible. A column holding ``''`` cannot say which of those were
    NULL before, and nothing needs it to: the code being rolled back to
    treats ``''`` and NULL alike, since every reader tests these columns
    for truth. ``reversible = True`` so ``migrate <app> zero`` still runs.

    **Not sufficient on its own as the final sweep before ``SET NOT
    NULL``.** ``MIN``/``MAX`` are read once, so a row whose pk falls
    below ``MAX`` but whose INSERT commits after the batch covering it
    has passed is never visited — two writers drawing pks 100 and 101
    where 101 commits first. Under READ COMMITTED no lock closes that.
    The release that adds the constraint must therefore stop the writers
    BEFORE it sweeps:

        1. ``ADD CONSTRAINT … CHECK (col IS NOT NULL) NOT VALID`` —
           instant, no scan, and from here no writer can insert a NULL;
        2. this operation, now racing nobody;
        3. ``VALIDATE CONSTRAINT`` — scans without blocking writes;
        4. ``SET NOT NULL``, whose own scan the valid CHECK lets Postgres
           skip;
        5. drop the CHECK.
    """

    reduces_to_sql = False
    reversible = True

    # A batch that waits on a row lock is worse than a batch that fails:
    # the connection carries `statement_timeout=30000`, so a collision
    # with a live UPDATE would block a customer's request for the full
    # thirty seconds. Failing fast instead surfaces the collision, and
    # the PreSync Job's own retry resumes — the walk is idempotent.
    lock_timeout = "3s"

    def __init__(
        self,
        model_name: str,
        fields: list[str],
        *,
        batch_size: int = 5000,
    ):
        if batch_size < 1:
            # A zero step never advances `start`: an infinite loop inside
            # the PreSync hook, ended only by `activeDeadlineSeconds`.
            raise ValueError(f"batch_size must be >= 1, got {batch_size!r}")
        self.model_name = model_name
        self.fields = fields
        self.batch_size = batch_size

    def state_forwards(self, app_label, state):
        pass

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        connection = schema_editor.connection
        model = to_state.apps.get_model(app_label, self.model_name)
        schema = getattr(connection, "schema_name", "public")
        target = f"{schema}.{model._meta.db_table}"
        # Raw SQL bypasses the router; Django's own operations make this
        # check for us, so doing it by hand is the price of raw SQL.
        if not self.allow_migrate_model(connection.alias, model):
            logger.info(
                "BackfillNullStringsToEmpty: %s — router declined, skipped",
                target,
            )
            return

        pk = model._meta.pk.column
        # `search_path` is `"<schema>", public` while a tenant migrates,
        # so an UNQUALIFIED name silently falls through to the public
        # schema's copy of the table when a tenant lacks its own —
        # rewriting public's rows once per tenant. Qualify it.
        table = f'"{schema}"."{model._meta.db_table}"'
        columns = [model._meta.get_field(f).column for f in self.fields]
        assignments = ", ".join(
            f'"{c}" = COALESCE("{c}", \'\')' for c in columns
        )
        predicate = " OR ".join(f'"{c}" IS NULL' for c in columns)

        with connection.cursor() as cursor:
            cursor.execute(f'SELECT MIN("{pk}"), MAX("{pk}") FROM {table}')
            low, high = cursor.fetchone()
            if low is None:
                logger.info(
                    "BackfillNullStringsToEmpty: %s — empty table, nothing "
                    "to rewrite",
                    target,
                )
                return
            if not isinstance(low, int):
                # The walk steps by adding an integer to the pk.
                raise TypeError(
                    f"{target} has a non-integer primary key "
                    f"({type(low).__name__}); the pk-range walk cannot "
                    f"step over it."
                )

            cursor.execute("SHOW lock_timeout")
            previous_lock_timeout = cursor.fetchone()[0]
            cursor.execute("SET lock_timeout = %s", [self.lock_timeout])
            try:
                updated = 0
                start = low
                while start <= high:
                    stop = start + self.batch_size
                    cursor.execute(
                        f"UPDATE {table} SET {assignments} "
                        f'WHERE "{pk}" >= %s AND "{pk}" < %s '
                        f"AND ({predicate})",
                        [start, stop],
                    )
                    updated += cursor.rowcount
                    start = stop
            finally:
                cursor.execute("SET lock_timeout = %s", [previous_lock_timeout])

        logger.info(
            "BackfillNullStringsToEmpty: %s (%s) — %s rows rewritten across "
            "pk %s..%s",
            target,
            ", ".join(self.fields),
            updated,
            low,
            high,
        )

    def database_backwards(
        self, app_label, schema_editor, from_state, to_state
    ):
        return

    def describe(self):
        return (
            f"Backfill NULL to '' on {self.model_name}.{', '.join(self.fields)}"
        )

    @property
    def migration_name_fragment(self):
        return f"backfill_{self.model_name.lower()}_empty_strings"


class AddUniqueConstraintAdaptively(Operation):
    """Add a unique constraint to a live table: refuse duplicates up front,
    build without blocking writes.

    ``AddConstraint`` emits a plain ``CREATE UNIQUE INDEX``, which holds a
    ``SHARE`` lock for the whole build, and so blocks every INSERT and
    UPDATE on the table. Postgres has no ``NOT VALID`` for uniqueness
    (``AddConstraintNotValid`` is for CHECK and foreign keys), and a
    *partial* unique index cannot be attached afterwards with ``ADD
    CONSTRAINT ... USING INDEX`` either, so the concurrent index build IS
    the constraint. Django itself builds a conditional ``UniqueConstraint``
    as exactly that index (``CREATE UNIQUE INDEX ... WHERE``), which is why
    this operation uses Django's own statement and only adds ``CONCURRENTLY
    IF NOT EXISTS`` to it. For the same reason as ``AddIndexAdaptively``,
    ``CONCURRENTLY`` is used only when no transaction is open (the PreSync
    ``migrate_schemas`` job); a tenant being provisioned replays history
    inside one, against an empty table, where the plain build is instant.

    **Existing duplicates fail the migration, loudly, before anything is
    built.** A concurrent unique build that meets a duplicate fails
    half-way and leaves an INVALID index behind; the up-front count turns
    that into an ``IntegrityError`` that names the duplicated values and
    leaves the database untouched. Nothing here deletes or merges rows:
    which of two orders is the real one is a decision for a person.
    The PreSync job then stops before the new image rolls and the old pods
    keep serving. After the data is fixed, re-running resumes: any INVALID
    leftover of an interrupted build is dropped first (``IF NOT EXISTS``
    would skip it).

    **A duplicate that arrives AFTER the count still fails the build**,
    and it can: the old pods keep inserting while the index is built. The
    build then fails the same half-way way, so a failed build drops its own
    INVALID index before re-raising instead of leaving it to cost every
    write until someone retries. The error that propagates is the build's.
    Only outside a transaction: inside one a failed statement leaves
    nothing behind, and the transaction is already aborted.

    ``statement_timeout`` is lifted for the build, and ``lock_timeout`` for a
    concurrent one, as in ``AddIndexAdaptively``. The migration using this
    MUST set ``atomic = False``, or the non-transactional branch can never be
    taken.
    """

    reduces_to_sql = False
    reversible = True

    #: How many duplicated values the failure message lists.
    reported_duplicates = 10

    def __init__(self, model_name: str, constraint: UniqueConstraint):
        self.model_name = model_name
        self.constraint = constraint

    # -- state -------------------------------------------------------
    def state_forwards(self, app_label, state):
        AddConstraint(self.model_name, self.constraint).state_forwards(
            app_label, state
        )

    # -- database ----------------------------------------------------
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        connection = schema_editor.connection
        model = to_state.apps.get_model(app_label, self.model_name)
        # Raw SQL bypasses the router (see ``AddIndexAdaptively``).
        if not self.allow_migrate_model(connection.alias, model):
            return

        name = self.constraint.name
        # A constraint Django builds as ALTER TABLE ... ADD CONSTRAINT (no
        # condition, no INCLUDE) takes the unique index it would create out of
        # our hands, and is refused: this operation is for the partial case.
        sql = _adaptive_build(
            connection,
            name,
            self.constraint.create_sql(model, schema_editor),
            create="CREATE UNIQUE INDEX ",
        )

        with connection.cursor() as cursor:
            previous = _lift_statement_timeout(cursor)
            try:
                _drop_if_invalid(cursor, name)
                self._refuse_duplicates(model, connection)
                try:
                    with _patient_unless_in_transaction(connection, cursor):
                        cursor.execute(sql)
                except Exception:
                    if not connection.in_atomic_block:
                        self._drop_failed_build(connection, cursor)
                    raise
            finally:
                _restore_statement_timeout(cursor, previous)

    def _drop_failed_build(self, connection, cursor) -> None:
        """Remove the INVALID index a failed ``CREATE INDEX CONCURRENTLY``
        leaves behind. Never raises: the build's own error is the one the
        operator needs, and a cleanup that fails is logged for them."""
        name = self.constraint.name
        try:
            with _patient_unless_in_transaction(connection, cursor):
                cursor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
        except Exception:
            logger.exception(
                "The build of %s failed and its INVALID index could not be "
                "dropped; drop it by hand before retrying",
                name,
            )

    def _refuse_duplicates(self, model, connection) -> None:
        rows = model._base_manager.using(connection.alias)
        if self.constraint.condition is not None:
            rows = rows.filter(self.constraint.condition)
        fields = self.constraint.fields
        # What the index is unique over: its columns, or its expressions.
        expressions = {
            f"expression_{position}": expression
            for position, expression in enumerate(self.constraint.expressions)
        }
        duplicated = (
            rows.order_by()
            .values(*fields, **expressions)
            .annotate(rows=Count("pk"), first_pk=Min("pk"))
            .filter(rows__gt=1)
        )
        total = duplicated.count()
        if not total:
            return
        # An expression's value is not listed: it may be a person's address,
        # and this message reaches the job's log. A row's id finds the group.
        listed = ", ".join(
            "{} on {} rows".format(
                [group[field] for field in fields]
                if fields
                else f"the value of row {group['first_pk']}",
                group["rows"],
            )
            for group in duplicated.order_by("-rows", "first_pk")[
                : self.reported_duplicates
            ]
        )
        over = fields or [str(e) for e in self.constraint.expressions]
        schema = getattr(connection, "schema_name", "public")
        raise IntegrityError(
            f"Cannot add unique constraint {self.constraint.name} on "
            f"{schema}.{model._meta.db_table}: {total} value(s) of "
            f"({', '.join(over)}) appear on more than one "
            f"row (first {self.reported_duplicates}: {listed}). Nothing was "
            "changed. Resolve the duplicates, then re-run the migration."
        )

    def database_backwards(
        self, app_label, schema_editor, from_state, to_state
    ):
        connection = schema_editor.connection
        model = from_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(connection.alias, model):
            return

        concurrently = "" if connection.in_atomic_block else "CONCURRENTLY"
        with connection.cursor() as cursor:
            previous = _lift_statement_timeout(cursor)
            try:
                with _patient_unless_in_transaction(connection, cursor):
                    cursor.execute(
                        f"DROP INDEX {concurrently} IF EXISTS "
                        f'"{self.constraint.name}"'
                    )
            finally:
                _restore_statement_timeout(cursor, previous)

    # -- reporting ---------------------------------------------------
    def describe(self):
        return (
            f"Create unique constraint {self.constraint.name} on "
            f"{self.model_name} (concurrently when not already in a "
            f"transaction; refuses existing duplicates)"
        )

    @property
    def migration_name_fragment(self):
        return f"{self.model_name.lower()}_{self.constraint.name.lower()}"
