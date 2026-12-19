"""A busy connection counts as leaked only past the bound. The worker ends
itself only if every connection counts as leaked and the database answers
(``core.db.pool_watch``).

The test database runs without the pool (``tests/conftest.py``), so each
test opens a backend of its own with a pool of one connection and a short
wait. Other backends on the same settings share that pool, the way the
threads of one worker do.
"""

from __future__ import annotations

import gc
import json
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import psycopg
import pytest
from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, OperationalError, connections
from psycopg_pool import PoolTimeout

from core.db import pool_watch
from core.db.backend import base
from core.db.backend.base import DatabaseWrapper
from core.logging import JsonFormatter

pytestmark = pytest.mark.django_db

WAIT_SECONDS = 0.3
# Below one wait: a connection taken before a wait is past it when the wait
# runs out.
SHORT_BOUND = 0.2
ENDS_WORKER = [mock.call(os.getpid(), signal.SIGTERM)]


class Server(psycopg.Connection):
    """The database, which a test can take away or break for new
    connections. Every connection made is kept with its parameters."""

    away = False
    broken = False
    made: list[dict[str, str]] = []

    @classmethod
    def connect(cls, *args, **kwargs):
        if cls.away:
            raise psycopg.OperationalError("the database is away")
        if cls.broken:
            raise RuntimeError("the check itself failed")
        made = super().connect(*args, **kwargs)
        cls.made.append(made.info.get_parameters())
        return made


@pytest.fixture
def server() -> Iterator[type[Server]]:
    class Fresh(Server):
        away = False
        broken = False
        made: list[dict[str, str]] = []

    yield Fresh


def settings_for(server: type[Server]) -> dict:
    default = connections[DEFAULT_DB_ALIAS].settings_dict
    return {
        **default,
        "CONN_MAX_AGE": 0,
        "OPTIONS": {
            **default["OPTIONS"],
            "pool": {
                "min_size": 1,
                "max_size": 1,
                "timeout": WAIT_SECONDS,
                "connection_class": server,
            },
        },
    }


@contextmanager
def backend_of(settings_dict: dict) -> Generator[DatabaseWrapper]:
    """A backend of its own with a pool. It keeps the default alias, the
    only one the test may use; the suite's own default connection has no
    pool, and pools are kept per alias, so the two share nothing."""
    backend = DatabaseWrapper(settings_dict, DEFAULT_DB_ALIAS)
    try:
        yield backend
    finally:
        backend.close()


@pytest.fixture
def backend(server) -> Iterator[DatabaseWrapper]:
    with backend_of(settings_for(server)) as backend:
        yield backend
        backend.close_pool()


@pytest.fixture
def leaked(backend, watch) -> Iterator[DatabaseWrapper]:
    """The pool's only connection, taken through the backend and never
    given back: the request that took it ended without closing it."""
    with backend_of(backend.settings_dict) as leaker:
        leaker.ensure_connection()
        yield leaker


@pytest.fixture
def watch() -> Iterator[pool_watch.PoolWatch]:
    fresh = pool_watch.PoolWatch()
    fresh.end_worker_when_stuck()
    with mock.patch.object(pool_watch, "watch", fresh):
        yield fresh


@pytest.fixture
def kill() -> Iterator[mock.MagicMock]:
    with mock.patch("os.kill") as kill:
        yield kill


@pytest.fixture
def short_bound(settings):
    settings.DB_POOL_LEAK_SECONDS = SHORT_BOUND


def wait_runs_out(backend: DatabaseWrapper) -> OperationalError:
    with pytest.raises(OperationalError) as raised:
        backend.ensure_connection()
    return raised.value


def test_an_unarmed_watch_records_nothing():
    watch = pool_watch.PoolWatch()
    pool, connection = object(), mock.Mock()
    watch.handed_out(pool, connection)
    assert watch._out == {}
    watch.given_back(pool, connection)
    assert watch._out == {}


def test_a_collected_connection_still_counts_as_leaked(watch, settings):
    pool, connection = object(), mock.Mock()
    reference = weakref.ref(connection)
    with mock.patch.object(time, "monotonic", return_value=0):
        watch.handed_out(pool, connection)
    del connection
    gc.collect()

    assert reference() is None
    settings.DB_POOL_LEAK_SECONDS = SHORT_BOUND
    with mock.patch.object(time, "monotonic", return_value=WAIT_SECONDS):
        assert watch._leaked(pool, {"pool_available": 0, "pool_max": 1}) is True


def test_giving_back_a_live_connection_clears_its_record(watch):
    pool, connection = object(), mock.Mock()
    watch.handed_out(pool, connection)
    assert watch._out[pool] == {weakref.ref(connection): mock.ANY}
    watch.given_back(pool, connection)
    assert watch._out[pool] == {}


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"connect_timeout": 0},
        {"connect_timeout": -1},
        {"connect_timeout": "bad"},
        {"connect_timeout": True},
        {"connect_timeout": float("inf")},
        {"connect_timeout": float("nan")},
    ],
)
def test_the_probe_requires_a_positive_connect_timeout(params):
    server = mock.MagicMock()
    with pytest.raises(ImproperlyConfigured) as raised:
        base._database_answers(server, params)
    assert str(raised.value) == (
        "Set DATABASES OPTIONS connect_timeout to a finite positive number "
        "of seconds for the pool watch."
    )
    server.connect.assert_not_called()


def test_a_stalled_probe_bounds_the_wait_and_prevents_another(settings, caplog):
    settings.DB_STATEMENT_TIMEOUT_MS = 75
    params = {"connect_timeout": 0.125}
    release = threading.Event()
    entered = threading.Event()
    server = mock.MagicMock()

    def stall(query):
        entered.set()
        assert release.wait(timeout=3), "the test never released the probe"

    server.connect.return_value.__enter__.return_value.execute.side_effect = (
        stall
    )
    try:
        start = time.monotonic()
        assert base._database_answers(server, params) is False
        elapsed = time.monotonic() - start
        assert 0.2 <= elapsed < 1
        assert entered.wait(timeout=1), "the probe never ran its query"
        assert [
            (record.levelname, record.getMessage())
            for record in caplog.records
            if record.name == base.__name__
        ] == [("ERROR", "The pool watch probe exceeded its 0.2 s deadline.")]
        assert base._database_answers(server, params) is False
        assert server.connect.call_count == 1
    finally:
        release.set()
        thread = base._probe_thread
        if thread is not None:
            thread.join(timeout=3)
            assert not thread.is_alive(), "the released probe never ended"

    assert thread is not None
    assert (thread.name, thread.daemon) == ("pool-watch-probe", True)
    assert base._database_answers(server, params) is True
    assert server.connect.call_count == 2
    server.connect.side_effect = psycopg.OperationalError(
        "the database is away"
    )
    assert base._database_answers(server, params) is False


def test_the_settings_use_the_watched_backend():
    assert type(connections[DEFAULT_DB_ALIAS]) is DatabaseWrapper


@pytest.mark.usefixtures("watch", "leaked", "short_bound")
def test_a_pool_whose_every_connection_leaked_ends_the_worker(
    backend, kill, caplog
):
    wait_runs_out(backend)

    assert kill.call_args_list == ENDS_WORKER
    # What the production log line carries: the pool's only connection
    # out, none free.
    logged = [
        json.loads(JsonFormatter().format(record))
        for record in caplog.records
        if record.name == pool_watch.__name__
    ]
    assert [
        (
            line["level"],
            line["pool"]["pool_size"],
            line["pool"]["pool_available"],
        )
        for line in logged
    ] == [("ERROR", 1, 0)]


@pytest.mark.usefixtures("watch")
@pytest.mark.parametrize(
    ("bound", "ends"),
    [
        # A bound longer than the query: the pool is busy, not leaking.
        (5.0, []),
        # The same hold with a bound below it reads as a leak, which is why
        # the settings refuse a bound a running statement could reach.
        (SHORT_BOUND, ENDS_WORKER),
    ],
)
def test_a_pool_busy_with_a_running_query_is_a_leak_only_past_the_bound(
    backend, kill, settings, bound, ends
):
    settings.DB_POOL_LEAK_SECONDS = bound
    holding = threading.Event()

    def run_a_slow_query():
        with backend_of(backend.settings_dict) as holder:
            holder.ensure_connection()
            holding.set()
            with holder.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(1.5)")

    query = threading.Thread(target=run_a_slow_query)
    query.start()
    try:
        assert holding.wait(timeout=5), "the slow query never connected"
        wait_runs_out(backend)
        wait_runs_out(backend)
    finally:
        query.join(timeout=10)

    assert not query.is_alive(), "the slow query never ended"
    assert kill.call_args_list == ends


@pytest.mark.usefixtures("watch", "leaked", "short_bound")
def test_a_database_that_is_away_ends_no_worker(backend, server, kill):
    server.away = True

    for _ in range(3):
        wait_runs_out(backend)

    assert kill.call_args_list == []


def test_close_keeps_the_next_holders_record(backend, watch):
    backend.ensure_connection()
    connection = backend.connection
    pool = backend.pool
    putconn = pool.putconn

    with backend_of(backend.settings_dict) as waiter:
        # Let the waiter take the connection before putconn returns.
        def hand_over(conn):
            putconn(conn)
            waiter.ensure_connection()

        with mock.patch.object(pool, "putconn", hand_over):
            backend.close()

        assert waiter.connection is connection
        assert watch._out[pool] == {weakref.ref(connection): mock.ANY}


@pytest.mark.usefixtures("watch")
def test_a_connection_given_back_no_longer_counts(backend, kill, settings):
    settings.DB_POOL_LEAK_SECONDS = 0.8
    # A request takes the connection and gives it back broken: the pool
    # replaces it with a new one, which another request then holds while a
    # wait runs out. Only the one given back is older than the bound.
    with backend_of(backend.settings_dict) as first:
        first.ensure_connection()
        first.connection.close()
    time.sleep(1)
    with backend_of(backend.settings_dict) as second:
        second.ensure_connection()
        wait_runs_out(backend)

    assert kill.call_args_list == []


@pytest.mark.usefixtures("watch", "leaked", "short_bound")
def test_a_check_that_fails_still_answers_with_the_pool_timeout(
    backend, server, kill, caplog
):
    server.broken = True

    raised = wait_runs_out(backend)

    assert type(raised.__cause__) is PoolTimeout
    assert kill.call_args_list == []
    assert [
        (record.name, record.levelname, type(record.exc_info[1]))
        for record in caplog.records
        if record.exc_info and record.name == "core.db.backend.base"
    ] == [("core.db.backend.base", "ERROR", RuntimeError)]


@pytest.mark.usefixtures("watch", "leaked", "short_bound", "kill")
def test_the_check_gives_up_on_a_lost_network_as_the_server_does(
    backend, server
):
    wait_runs_out(backend)

    probe = server.made[-1]
    gives_up_after = (
        django_settings.DB_TCP_KEEPALIVES_IDLE
        + django_settings.DB_TCP_KEEPALIVES_INTERVAL
        * django_settings.DB_TCP_KEEPALIVES_COUNT
    )
    assert {
        name: probe[name]
        for name in (
            "keepalives_idle",
            "keepalives_interval",
            "keepalives_count",
            "tcp_user_timeout",
        )
    } == {
        "keepalives_idle": str(django_settings.DB_TCP_KEEPALIVES_IDLE),
        "keepalives_interval": str(django_settings.DB_TCP_KEEPALIVES_INTERVAL),
        "keepalives_count": str(django_settings.DB_TCP_KEEPALIVES_COUNT),
        "tcp_user_timeout": str(gives_up_after * 1000),
    }


@pytest.mark.usefixtures("short_bound")
def test_a_process_that_is_not_a_server_worker_is_never_ended(backend, kill):
    # The same leak as elsewhere, seen by a watch that was never switched
    # on: only the switch keeps this process alive.
    with (
        mock.patch.object(pool_watch, "watch", pool_watch.PoolWatch()),
        backend_of(backend.settings_dict) as leaker,
    ):
        leaker.ensure_connection()
        for _ in range(3):
            wait_runs_out(backend)

    assert kill.call_args_list == []


@pytest.mark.parametrize(
    ("bound", "refusal"),
    [
        (
            "30",
            (
                "django.core.exceptions.ImproperlyConfigured: "
                "DB_POOL_LEAK_SECONDS=30 must be longer than the statement "
                "timeout (30 s): a connection running a statement would "
                "count as leaked."
            ),
        ),
        ("30.5", None),
        (
            "nan",
            (
                "django.core.exceptions.ImproperlyConfigured: "
                "DB_POOL_LEAK_SECONDS=nan must be finite: the watch needs "
                "a time limit to detect leaked connections."
            ),
        ),
        (
            "inf",
            (
                "django.core.exceptions.ImproperlyConfigured: "
                "DB_POOL_LEAK_SECONDS=inf must be finite: the watch needs "
                "a time limit to detect leaked connections."
            ),
        ),
    ],
)
def test_the_settings_refuse_a_leak_bound_a_statement_can_reach(bound, refusal):
    loaded = subprocess.run(
        [sys.executable, "-c", "import settings.database"],
        cwd=django_settings.BASE_DIR,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(django_settings.BASE_DIR) / "src"),
            "DB_POOL_LEAK_SECONDS": bound,
            # CI sets FORCE_COLOR, which colours the traceback's last line;
            # PYTHON_COLORS outranks it.
            "PYTHON_COLORS": "0",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    last_line = loaded.stderr.strip().splitlines()[-1:] or [None]
    assert (loaded.returncode == 0, last_line[0]) == (
        refusal is None,
        refusal,
    )
