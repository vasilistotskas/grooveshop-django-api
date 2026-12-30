"""The serving records and the preflight that judges from them.

A deploy migrates in the PreSync hook and its pods roll only once the hook
passed, so what a schema has applied is not always what serves it: an
attempt that stopped half way, or a hook that failed after
``migrate_schemas``, leaves migrations applied that no pod has. A hook that
passed starts a rollout that may stall or never be confirmed, and a rollback
leaves the newer release's migrations applied. The PostSync hook records
what serves (``record_serving_migrations``); the PreSync hook's last step
marks a release that may serve (``mark_migrations_may_serve``). The
preflight judges from the record and from every pending marker.

Each case migrates the test database back and forth inside the ``TestCase``
transaction (transactional DDL), so the worker's database ends where it began.
The real graph supplies both shapes: ``notification`` 0021 adds a column and
0022 builds a unique constraint on it in a migration of its own; ``shipping``
0027 takes a column out of state and 0028 drops it with ``contract_of`` 0027.
A release older than the test's graph is a loader without a migration and
everything that depends on it. Counts are derived from the loader, so a
migration added later to these apps keeps the cases true.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import (
    DEFAULT_DB_ALIAS,
    DataError,
    IntegrityError,
    connection,
    connections,
    migrations,
    transaction,
)
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.exceptions import CircularDependencyError
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django_tenants.utils import get_public_schema_name
lazy from django.db import TenantDatabaseWrapper

from core.db.serving_migrations import (
    LOCK_KEY,
    Keys,
    ServingMigration,
    UnconfirmedMigration,
    hold_lock,
    read_serving,
    reading_lock,
    release_keys,
    schema_names,
    use_schema,
    write_record,
    write_unconfirmed,
)
from tenant.models import Tenant
from tests.utils.concurrency import in_thread
from tests.utils.migrations import migrate

NOTIFICATION_SERVES = (
    "notification",
    "0020_remove_german_translations_after_rollout",
)
NOTIFICATION_COLUMN = ("notification", "0021_dispatch_key_pushed_at")
NOTIFICATION_UNIQUE = ("notification", "0022_notification_dispatch_key_unique")
SHIPPING_SERVES = ("shipping", "0026_shipping_rate_zone_rerun")
SHIPPING_EXPAND = ("shipping", "0027_shipping_rate_country_out_of_state")
SHIPPING_CONTRACT = ("shipping", "0028_shipping_rate_drop_country_column")
LOADER = "core.db.serving_migrations.MigrationLoader"
PREFLIGHT = "core.management.commands.migration_preflight"
WAIT = 30

UNIQUE_BLOCK = (
    "BLOCK notification.0022_notification_dispatch_key_unique: Create "
    "unique constraint notification_dispatch_key_unique on notification "
    "(concurrently when not already in a transaction; refuses existing "
    "duplicates)"
)
CONTRACT_BLOCK = (
    "BLOCK shipping.0028_shipping_rate_drop_country_column: Raw SQL operation"
)
CONTRACT_PENDING = (
    "      contract_of shipping.0027_shipping_rate_country_out_of_state is "
    "pending in this same deploy; deploy the release that contains it first"
)


def read_record(connection: BaseDatabaseWrapper) -> Keys | None:
    return read_serving(connection)[0]


def read_unconfirmed(connection: BaseDatabaseWrapper) -> list[Keys]:
    return read_serving(connection)[1]


def _migrate_to_the_end() -> None:
    migrate(*MigrationLoader(connection).graph.leaf_nodes())


def _record(*older: tuple[str, str]) -> str:
    """The PostSync hook, run by a release whose graph lacks ``older``."""
    return _call("record_serving_migrations", older)


def _mark(*older: tuple[str, str]) -> str:
    """The PreSync hook's last step, run by a release whose graph lacks
    ``older``."""
    return _call("mark_migrations_may_serve", older)


def _call(command: str, older: tuple[tuple[str, str], ...]) -> str:
    out = StringIO()
    with pytest.MonkeyPatch.context() as patch:
        if older:
            patch.setattr(LOADER, _loader_without(*older))
        call_command(command, stdout=out)
    return out.getvalue()


def _in_public[T](read: Callable[[BaseDatabaseWrapper], T]) -> T:
    use_schema(connection, get_public_schema_name())
    try:
        return read(connection)
    finally:
        connection.set_schema_to_public()


def _applied_in_the_graph() -> Keys:
    loader = MigrationLoader(connection)
    return frozenset(loader.applied_migrations) & frozenset(loader.graph.nodes)


def _line(record: Keys, unconfirmed: int = 0) -> str:
    """Public's preflight line, from the loader: every node of the graph
    outside what the record and the schema share is pending."""
    loader = MigrationLoader(connection)
    graph = frozenset(loader.graph.nodes)
    applied = frozenset(loader.applied_migrations)
    line = f"{get_public_schema_name()}: {len(graph - (applied & record))} "
    line += "pending"
    if beyond := len((applied & graph) - record):
        line += f", {beyond} applied that the serving release does not have"
    if unconfirmed:
        line += (
            f"; judged too from {unconfirmed} release(s) that may serve, "
            "unconfirmed"
        )
    return line


def _preflight() -> list[str]:
    out = StringIO()
    call_command("migration_preflight", stdout=out, stderr=StringIO())
    return out.getvalue().splitlines()


def _public_and_verdict(lines: list[str]) -> list[str]:
    """Public's line and the verdict: this lane's store rows have schemas
    with nothing applied, whose lines say only how much is pending."""
    return [lines[0], lines[-1]]


def _refusal() -> tuple[list[str], list[str]]:
    out, err = StringIO(), StringIO()
    with pytest.raises(CommandError, match="would break the release"):
        call_command("migration_preflight", stdout=out, stderr=err)
    return out.getvalue().splitlines(), err.getvalue().splitlines()


def _blocks(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("BLOCK ")]


class TestTheRecords(TestCase):
    def test_it_records_what_the_schema_applied_of_the_graph(self):
        out = _record()

        assert _in_public(read_record) == _applied_in_the_graph()
        assert out.splitlines()[0] == (
            f"{get_public_schema_name()}: {len(_applied_in_the_graph())} "
            "recorded"
        )

    def test_a_new_record_replaces_the_one_before(self):
        _record()
        migrate(NOTIFICATION_SERVES)

        _record()

        record = _in_public(read_record)
        assert record == _applied_in_the_graph()
        assert NOTIFICATION_COLUMN not in record

    def test_the_preflight_writes_nothing(self):
        migrate(NOTIFICATION_SERVES)

        _preflight()

        assert _in_public(read_record) is None
        assert _in_public(read_unconfirmed) == []

    def test_a_mark_adds_the_release_beside_the_record(self):
        migrate(NOTIFICATION_SERVES)
        _record()
        migrate(NOTIFICATION_COLUMN)

        out = _mark()

        assert _in_public(read_unconfirmed) == [_applied_in_the_graph()]
        assert NOTIFICATION_COLUMN not in _in_public(read_record)
        assert out.splitlines()[0] == (
            f"{get_public_schema_name()}: {len(_applied_in_the_graph())} marked"
        )

    def test_the_record_and_the_markers_are_read_in_one_statement(self):
        migrate(NOTIFICATION_SERVES)
        _record()
        recorded = _applied_in_the_graph()
        migrate(NOTIFICATION_COLUMN)
        _mark()

        with CaptureQueriesContext(connection) as queries:
            record, markers = _in_public(read_serving)

        reads = [
            query["sql"]
            for query in queries.captured_queries
            if "serving_migrations" in query["sql"]
        ]
        assert len(reads) == 1
        assert " UNION ALL " in reads[0]
        assert record == recorded
        assert markers == [_applied_in_the_graph()]

    def test_marking_the_same_release_twice_keeps_one_marker(self):
        _mark()

        _mark()

        assert _in_public(read_unconfirmed) == [_applied_in_the_graph()]

    def test_a_record_clears_the_markers(self):
        migrate(NOTIFICATION_COLUMN)
        _mark()
        _mark(NOTIFICATION_COLUMN)

        _record()

        assert _in_public(read_unconfirmed) == []

    def test_a_store_deleted_since_the_rows_were_read_is_skipped(self):
        # Its row is still listed and its schema is gone: a store deleted
        # between the listing and its write.
        gone = Tenant(
            schema_name="gone_store",
            name="Gone",
            slug="gone",
            owner_email="gone@example.com",
        )
        gone.auto_create_schema = False
        gone.save()

        lines = _record().splitlines()

        assert "gone_store: gone, skipped" in lines
        assert _in_public(read_record) == _applied_in_the_graph()

    def test_a_store_dropped_during_its_write_is_skipped(self):
        # destroy_tenant, on a connection of its own, commits its DROP
        # SCHEMA after the writer listed the store and before it wrote there.
        destroyer = connections.create_connection(DEFAULT_DB_ALIAS)
        self.addCleanup(destroyer.close)
        self.addCleanup(_drop_schema, destroyer, "dropped_store")
        with destroyer.cursor() as cursor:
            cursor.execute("CREATE SCHEMA dropped_store")
        store = Tenant(
            schema_name="dropped_store",
            name="Dropped",
            slug="dropped",
            owner_email="dropped@example.com",
        )
        store.auto_create_schema = False
        store.save()

        class RecorderDuringTheDestroy(MigrationRecorder):
            def __init__(self, connection: TenantDatabaseWrapper) -> None:
                if connection.schema_name == "dropped_store":
                    _drop_schema(destroyer, "dropped_store")
                super().__init__(connection)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "core.db.serving_migrations.MigrationRecorder",
                RecorderDuringTheDestroy,
            )
            lines = _record().splitlines()

        assert "dropped_store: gone, skipped" in lines
        assert _in_public(read_record) == _applied_in_the_graph()

    def test_a_failure_in_a_store_that_exists_undoes_the_whole_write(self):
        # A lock timeout or a deadlock in a live store: the store is still
        # there, so the write fails as a whole, and public keeps the record
        # it had rather than one the store never got.
        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA live_store")
        store = Tenant(
            schema_name="live_store",
            name="Live",
            slug="live",
            owner_email="live@example.com",
        )
        store.auto_create_schema = False
        store.save()
        _record(NOTIFICATION_COLUMN)
        before = _in_public(read_record)

        def fails_in_the_store(
            connection: TenantDatabaseWrapper, keys: Keys
        ) -> None:
            if connection.schema_name == "live_store":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1 / 0")
            write_record(connection, keys)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "core.management.commands.record_serving_migrations."
                "write_record",
                fails_in_the_store,
            )
            with pytest.raises(DataError, match="division by zero"):
                _record()

        assert NOTIFICATION_COLUMN not in before
        assert _in_public(read_record) == before

    def test_a_migration_is_recorded_once(self):
        _record()
        app, name = NOTIFICATION_COLUMN

        use_schema(connection, get_public_schema_name())
        try:
            with pytest.raises(IntegrityError), transaction.atomic():
                ServingMigration.objects.create(app=app, name=name)
        finally:
            connection.set_schema_to_public()


def _drop_schema(session: BaseDatabaseWrapper, schema_name: str) -> None:
    with session.cursor() as cursor:
        cursor.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')


def _locks_held() -> int:
    """How many holds of the lock this session has, of either level."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
            "AND pid = pg_backend_pid() AND objid = %s",
            [LOCK_KEY],
        )
        return cursor.fetchone()[0]


def _holds_the_lock() -> bool:
    return _locks_held() == 1


# A transaction-level lock lasts until the class's transaction ends, so each
# writer is checked in a class of its own.
class TestTheRecordTakesTheLock(TestCase):
    def test_it_holds_the_advisory_lock(self):
        assert not _holds_the_lock()

        _record()

        assert _holds_the_lock()


class TestTheMarkTakesTheLock(TestCase):
    def test_it_holds_the_advisory_lock(self):
        assert not _holds_the_lock()

        _mark()

        assert _holds_the_lock()


class TestTheReadingLockInATransaction(TestCase):
    def test_a_failure_in_the_block_surfaces_and_leaves_no_hold(self):
        # Inside a transaction the hold is the transaction's: a statement
        # that fails in the block is the error raised, and the rollback
        # takes the hold with it.
        with (
            pytest.raises(DataError, match="division by zero"),
            transaction.atomic(),
            reading_lock(connection),
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT 1 / 0")

        assert _locks_held() == 0


def _drop_serving_tables(schemas: list[str]) -> None:
    """What a test that commits leaves of the two tables, in *schemas*."""
    with connection.cursor() as cursor:
        for schema_name in schemas:
            for model in (ServingMigration, UnconfirmedMigration):
                cursor.execute(
                    f'DROP TABLE IF EXISTS "{schema_name}".'
                    f'"{model._meta.db_table}"'
                )


@pytest.mark.django_db(transaction=True)
def test_no_hold_of_the_lock_outlives_the_preflight():
    # Outside a transaction the hold is the session's, so only its own
    # unlock ends it: a hold left behind would keep every writer waiting
    # until the PreSync pod's session ends.
    _preflight()

    assert _locks_held() == 0


# A few hundred milliseconds, and a loader build that sleeps three times
# as long: production's ``idle_in_transaction_session_timeout`` (10 s,
# ``settings.database``) met by a slow PreSync pod.
IDLE_TIMEOUT = "200ms"
SLOW_BUILD_SECONDS = 0.6


@pytest.mark.django_db(transaction=True)
def test_the_preflight_outlasts_the_idle_transaction_timeout():
    # The loader builds run between the read's statements. Inside one
    # transaction, a build slower than the timeout would end the
    # transaction and fail the preflight, and with it every deploy.
    def slow_build(self: MigrationLoader) -> None:
        time.sleep(SLOW_BUILD_SECONDS)
        MigrationLoader.build_graph(self)

    with connection.cursor() as cursor:
        cursor.execute(
            f"SET idle_in_transaction_session_timeout = '{IDLE_TIMEOUT}'"
        )
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(f"{PREFLIGHT}._ServingLoader.build_graph", slow_build)
            lines = _preflight()
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET idle_in_transaction_session_timeout")

    assert lines[-1] == "migration preflight: safe"


@pytest.mark.django_db(transaction=True)
def test_a_writer_waits_for_the_whole_read():
    # The preflight pauses inside its read of public; a PostSync hook's
    # record must wait until the read ends, not only until the lock was
    # taken.
    schemas = schema_names(connection)
    read = read_serving
    reading, resume = threading.Event(), threading.Event()
    reader_failures: list[BaseException] = []
    writer_failures: list[BaseException] = []

    def paused_read(
        connection: BaseDatabaseWrapper,
    ) -> tuple[Keys | None, list[Keys]]:
        reading.set()
        resume.wait(WAIT)
        return read(connection)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(f"{PREFLIGHT}.read_serving", paused_read)
            reader = in_thread(_preflight, reader_failures)
            assert reading.wait(WAIT)
            writer = in_thread(_record, writer_failures)
            blocked = writer.blocked_within(WAIT)
            resume.set()
            reader.finish(WAIT)
            writer.finish(WAIT)
        recorded = _in_public(read_record)
    finally:
        resume.set()
        _drop_serving_tables(schemas)

    assert blocked
    assert reader_failures == []
    assert writer_failures == []
    assert recorded == _applied_in_the_graph()


@pytest.mark.django_db(transaction=True)
def test_the_preflight_waits_for_a_first_record_and_sees_it_whole():
    # The runbook's ``record_serving_migrations`` run by hand can overlap a
    # PreSync preflight, and the first record of a schema creates its
    # tables. The writer below holds the lock, creates the record of a
    # release without 0022 and a marker beside it in one transaction, and
    # waits. The preflight must wait for it, then judge from both: read
    # meanwhile, it would see no table, or one without the other, and judge
    # from what the schema applied.
    public = get_public_schema_name()
    graph = MigrationLoader(None).graph
    newer = set(graph.backwards_plan(NOTIFICATION_UNIQUE))
    applied = _in_public(release_keys)
    record = applied - newer
    assert _in_public(read_serving) == (None, [])
    written, waited = threading.Event(), threading.Event()
    writer_failures: list[BaseException] = []
    refusals: list[BaseException] = []
    out, err = StringIO(), StringIO()

    def first_record() -> None:
        with transaction.atomic():
            hold_lock(connection)
            use_schema(connection, public)
            write_record(connection, record)
            write_unconfirmed(connection, applied)
            written.set()
            waited.wait(WAIT)

    def preflight() -> None:
        call_command("migration_preflight", stdout=out, stderr=err)

    try:
        writer = in_thread(first_record, writer_failures)
        assert written.wait(WAIT)
        reader = in_thread(preflight, refusals)
        blocked = reader.blocked_within(WAIT)
        waited.set()
        writer.finish(WAIT)
        reader.finish(WAIT)
    finally:
        waited.set()
        _drop_serving_tables([public])

    assert blocked
    assert writer_failures == []
    assert [type(refusal) for refusal in refusals] == [CommandError]
    assert out.getvalue().splitlines()[0] == _line(record, unconfirmed=1)
    assert _blocks(err.getvalue().splitlines()) == [UNIQUE_BLOCK]


class TestJudgedFromTheServingRelease(TestCase):
    def test_a_retry_after_a_partial_apply_passes(self):
        # The first attempt committed 0021; 0022 timed out on its lock, so
        # the hook never reached its last step and marked nothing.
        migrate(NOTIFICATION_SERVES)
        _record()
        migrate(NOTIFICATION_COLUMN)

        lines = _preflight()

        assert _in_public(read_unconfirmed) == []
        assert _public_and_verdict(lines) == [
            _line(_in_public(read_record)),
            "migration preflight: safe",
        ]

    def test_without_a_record_what_is_applied_serves(self):
        migrate(NOTIFICATION_COLUMN)

        _out, err = _refusal()

        assert err[0] == UNIQUE_BLOCK

    def test_a_release_whose_hook_finished_counts_as_serving(self):
        # The hook of the release with 0021 finished and marked it; its
        # rollout never became healthy, so the record still names the one
        # before. Its pods may serve: 0022 constrains a column they write.
        migrate(NOTIFICATION_SERVES)
        _record()
        migrate(NOTIFICATION_COLUMN)
        _mark(NOTIFICATION_UNIQUE)

        out, err = _refusal()

        assert out[0] == _line(_in_public(read_record), unconfirmed=1)
        assert _blocks(err) == [UNIQUE_BLOCK]

    def test_a_record_written_while_the_preflight_reads_is_seen_whole(self):
        # The release with 0021 marked itself; its PostSync hook commits the
        # record of it, clearing the marker, while the preflight reads. The
        # preflight judges from the record before and that marker, or from
        # the new record: from a set with 0021 either way, never from the
        # record before alone.
        migrate(NOTIFICATION_SERVES)
        _record()
        migrate(NOTIFICATION_COLUMN)
        _mark(NOTIFICATION_UNIQUE)
        read = read_serving
        written: list[str] = []

        def postsync_meanwhile(
            connection: TenantDatabaseWrapper,
        ) -> tuple[Keys | None, list[Keys]]:
            seen = read(connection)
            if not written:
                written.append(connection.schema_name)
                write_record(connection, release_keys(connection))
            return seen

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "core.management.commands.migration_preflight.read_serving",
                postsync_meanwhile,
            )
            _out, err = _refusal()

        assert written == [get_public_schema_name()]
        assert _in_public(read_unconfirmed) == []
        assert _blocks(err) == [UNIQUE_BLOCK]

    def test_a_confirmed_rollback_judges_from_the_record_alone(self):
        # The release with 0021 marked itself and never became healthy; the
        # pin went back to the release before, whose hook marked its graph
        # and whose PostSync hook recorded it. Then the deploy is pinned
        # again: judged from the release that serves, as an accurate record.
        migrate(NOTIFICATION_COLUMN)
        _mark(NOTIFICATION_UNIQUE)
        _mark(NOTIFICATION_COLUMN)
        _record(NOTIFICATION_COLUMN)

        lines = _preflight()

        assert NOTIFICATION_COLUMN not in _in_public(read_record)
        assert _public_and_verdict(lines) == [
            _line(_in_public(read_record)),
            "migration preflight: safe",
        ]

    def test_a_contract_after_a_hook_that_failed_past_migrate_is_refused(self):
        # The deploy applied its expand everywhere, then a later gate of the
        # hook failed: the release before it still serves, and the next
        # commit's contract may not drop what that release reads.
        migrate(SHIPPING_SERVES)
        _record()
        _migrate_to_the_end()

        _out, err = _refusal()

        assert _blocks(err) == [CONTRACT_BLOCK]
        assert CONTRACT_PENDING in err

    def test_a_contract_after_a_rollback_whose_postsync_failed_is_refused(
        self,
    ):
        # The release with the expand served and was recorded; the image
        # rolled back to the release before it, whose hook marked its graph
        # and whose PostSync hook failed. That release may serve, and reads
        # the column the contract drops.
        migrate(SHIPPING_EXPAND)
        _record(SHIPPING_CONTRACT)
        _mark(SHIPPING_EXPAND)

        _out, err = _refusal()

        assert _blocks(err) == [CONTRACT_BLOCK]
        assert CONTRACT_PENDING in err

    def test_a_retry_still_refuses_an_unsafe_pending_migration(self):
        migrate(
            NOTIFICATION_SERVES, ("blog", "0036_copy_seo_into_translations")
        )
        _record()
        migrate(NOTIFICATION_COLUMN)

        _out, err = _refusal()

        assert _blocks(err) == [
            "BLOCK blog.0037_remove_shared_seo_fields: Remove field "
            f"shared_seo_{field} from blogpost"
            for field in ("description", "keywords", "title")
        ]

    def test_a_pin_reverted_to_the_release_before_records_its_graph(self):
        # The deploy committed 0021 and never finished; the pin went back to
        # the release before, whose graph has neither 0021 nor 0022, and its
        # PostSync hook recorded what serves. Then the deploy is pinned again.
        migrate(NOTIFICATION_COLUMN)
        _record(NOTIFICATION_COLUMN)

        lines = _preflight()

        record = _in_public(read_record)
        assert NOTIFICATION_COLUMN not in record
        assert _public_and_verdict(lines) == [
            _line(record),
            "migration preflight: safe",
        ]


SQUASH = ("notification", "0021_squashed_0022_test")
DROP_AFTER_SQUASH = ("notification", "0023_remove_pushed_at_test")
AFTER_UNIQUE = ("notification", "0023_after_unique_test")
DROP_BLOCK = (
    "BLOCK notification.0023_remove_pushed_at_test: Remove field pushed_at "
    "from notificationuser"
)


def _squashed_image(
    *, drop: bool, cycle: bool = False
) -> Callable[[MigrationLoader], None]:
    """``load_disk`` of an image whose ``notification`` 0021 and 0022 are
    squashed into one migration, followed, with ``drop``, by a plain drop of
    the column 0021 added. With ``cycle``, the squash also depends on a
    migration that depends on 0022: once the squash replaces 0022, the two
    depend on each other."""
    load_disk = MigrationLoader.load_disk

    def load(self: MigrationLoader) -> None:
        load_disk(self)
        squash = migrations.Migration(SQUASH[1], SQUASH[0])
        squash.replaces = [NOTIFICATION_COLUMN, NOTIFICATION_UNIQUE]
        squash.dependencies = [NOTIFICATION_SERVES]
        squash.operations = [
            *self.disk_migrations[NOTIFICATION_COLUMN].operations,
            *self.disk_migrations[NOTIFICATION_UNIQUE].operations,
        ]
        self.disk_migrations[SQUASH] = squash
        if cycle:
            after = migrations.Migration(AFTER_UNIQUE[1], AFTER_UNIQUE[0])
            after.dependencies = [NOTIFICATION_UNIQUE]
            self.disk_migrations[AFTER_UNIQUE] = after
            squash.dependencies = [*squash.dependencies, AFTER_UNIQUE]
        if drop:
            removal = migrations.Migration(
                DROP_AFTER_SQUASH[1], DROP_AFTER_SQUASH[0]
            )
            removal.dependencies = [SQUASH]
            removal.operations = [
                migrations.RemoveField("notificationuser", "pushed_at")
            ]
            self.disk_migrations[DROP_AFTER_SQUASH] = removal

    return load


NAMES_AN_ORIGINAL = ("blog", "9999_after_notification_unique_test")
# Bound at import, before any test patches ``load_disk``.
_load_the_squash = _squashed_image(drop=False)


def _squash_without_its_originals(self: MigrationLoader) -> None:
    """``load_disk`` of an image that keeps the squash of ``notification``
    0021 and 0022 and has deleted the two originals, with a migration of
    another app that still names 0022."""
    _load_the_squash(self)
    del self.disk_migrations[NOTIFICATION_COLUMN]
    del self.disk_migrations[NOTIFICATION_UNIQUE]
    blog = {key for key in self.disk_migrations if key[0] == "blog"}
    depended_on = {
        dependency
        for key in blog
        for dependency in self.disk_migrations[key].dependencies
    }
    (blog_leaf,) = blog - depended_on
    later = migrations.Migration(NAMES_AN_ORIGINAL[1], NAMES_AN_ORIGINAL[0])
    later.dependencies = [blog_leaf, NOTIFICATION_UNIQUE]
    self.disk_migrations[NAMES_AN_ORIGINAL] = later


class TestASquashedRelease(TestCase):
    """The deploy squashes migrations the record names one by one."""

    def test_a_drop_of_a_column_the_squash_replaced_blocks(self):
        # The release that serves has 0021 and 0022 and recorded them; the
        # deploy squashes them and drops the column 0021 added.
        _record()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squashed_image(drop=True)
            )
            _out, err = _refusal()

        assert _blocks(err) == [DROP_BLOCK]

    def test_a_squash_whose_originals_are_deleted_is_recorded(self):
        # The image keeps the squash, has deleted its originals, and another
        # app still names one: the record holds the rows it has files for.
        recorded = _applied_in_the_graph() - {
            NOTIFICATION_COLUMN,
            NOTIFICATION_UNIQUE,
        }

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squash_without_its_originals
            )
            _record()

        assert _in_public(read_record) == recorded

    def test_a_squash_whose_originals_are_deleted_is_judged(self):
        # The record names the originals; the image keeps their squash, has
        # deleted them, and adds a migration that still names one. Django
        # remaps that dependency to the squash, and the preflight judges the
        # new migration alone.
        _record()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squash_without_its_originals
            )
            lines = _preflight()

        assert _public_and_verdict(lines) == [
            f"{get_public_schema_name()}: 1 pending",
            "migration preflight: safe",
        ]

    def test_a_squash_the_record_holds_passes(self):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squashed_image(drop=False)
            )
            _record()
            lines = _preflight()

        assert _public_and_verdict(lines) == [
            f"{get_public_schema_name()}: 0 pending",
            "migration preflight: safe",
        ]

    def test_a_squash_served_in_part_judges_from_its_originals(self):
        # The release that serves has 0021 and not 0022 (its record lacks
        # 0022); the schema has both. For the serving rows the squash is part
        # applied, so Django keeps the originals: 0022 constrains a column the
        # serving release writes, and the drop removes one it reads.
        _record(NOTIFICATION_UNIQUE)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squashed_image(drop=True)
            )
            _out, err = _refusal()

        assert _blocks(err) == [UNIQUE_BLOCK, DROP_BLOCK]

    def test_a_squash_none_of_which_serves_is_new_in_the_deploy(self):
        # The release that serves has neither 0021 nor 0022: the squash and
        # the drop after it are both new in this deploy, on columns no
        # serving pod reads.
        _record(NOTIFICATION_COLUMN)
        out, err = StringIO(), StringIO()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squashed_image(drop=True)
            )
            call_command("migration_preflight", stdout=out, stderr=err)

        assert err.getvalue() == ""
        assert out.getvalue().splitlines()[-1] == "migration preflight: safe"

    def test_a_squash_row_the_record_lacks_still_counts_as_served(self):
        # The squash image ran once and migrate wrote the squash's own row;
        # the pin then went back to a release without the squash, whose
        # record names the originals only. Pinned again, the squash serves
        # through its originals and is not counted as applied beyond them.
        MigrationRecorder(connection).record_applied(*SQUASH)
        _record()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader, "load_disk", _squashed_image(drop=False)
            )
            lines = _preflight()

        assert _public_and_verdict(lines) == [
            f"{get_public_schema_name()}: 0 pending",
            "migration preflight: safe",
        ]

    def test_a_squash_that_closes_a_cycle_for_the_serving_rows_is_refused(
        self,
    ):
        # The schema has 0021 and not 0022, so Django's own loader keeps the
        # originals and sees no cycle. The release that serves has neither:
        # for its rows the squash replaces both and closes the cycle, which
        # ``migrate`` would refuse on such a schema.
        migrate(NOTIFICATION_COLUMN)
        _record(NOTIFICATION_COLUMN)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                MigrationLoader,
                "load_disk",
                _squashed_image(drop=False, cycle=True),
            )
            with pytest.raises(CircularDependencyError) as refused:
                _preflight()

        # The cycle is named from wherever Django's search entered it.
        (cycle,) = refused.value.args
        assert sorted(cycle.split(", ")) == sorted(
            f"{app}.{name}" for app, name in (AFTER_UNIQUE, SQUASH)
        )


def _loader_without(*keys: tuple[str, str]) -> type[MigrationLoader]:
    """A loader whose files lack ``keys`` and every migration that depends
    on them, in any app: an older image, whatever was added since."""

    class OlderLoader(MigrationLoader):
        def load_disk(self) -> None:
            super().load_disk()
            graph = MigrationLoader(None).graph
            newer = {node for key in keys for node in graph.backwards_plan(key)}
            for node in newer:
                del self.disk_migrations[node]

    return OlderLoader
