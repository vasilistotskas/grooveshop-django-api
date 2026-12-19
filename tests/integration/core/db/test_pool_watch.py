"""A worker whose pool hands out nothing while the database answers ends
itself; a database that is away ends no worker (``core.db.pool_watch``).

The test database runs without the pool (``tests/conftest.py``), so each
test opens a backend of its own with a pool of one connection and a short
wait, and holds that connection to leave the pool with nothing to hand out.
"""

from __future__ import annotations

import json
import os
import signal
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from unittest import mock

import psycopg
import pytest
from django.db import DEFAULT_DB_ALIAS, OperationalError, connections

from core.db import pool_watch
from core.db.backend.base import DatabaseWrapper
from core.logging import JsonFormatter

pytestmark = pytest.mark.django_db

WAIT_SECONDS = 0.3


class RefusedServer(psycopg.Connection):
    """A database that is away: every new connection is refused."""

    @classmethod
    def connect(cls, *args, **kwargs):
        raise psycopg.OperationalError("the database is away")


@contextmanager
def open_backend(**pool_options) -> Generator[DatabaseWrapper]:
    """A backend of its own with a pool. It keeps the default alias, the
    only one the test may use; the suite's own default connection has no
    pool, and pools are kept per alias, so the two share nothing."""
    default = connections[DEFAULT_DB_ALIAS].settings_dict
    backend = DatabaseWrapper(
        {
            **default,
            "CONN_MAX_AGE": 0,
            "OPTIONS": {
                **default["OPTIONS"],
                "pool": {
                    "min_size": 1,
                    "max_size": 1,
                    "timeout": WAIT_SECONDS,
                    **pool_options,
                },
            },
        },
        DEFAULT_DB_ALIAS,
    )
    try:
        yield backend
    finally:
        backend.close()
        backend.close_pool()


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
def backend() -> Iterator[DatabaseWrapper]:
    with open_backend() as backend:
        yield backend


@pytest.fixture
def held(backend) -> Iterator[list[psycopg.Connection]]:
    """The pool's only connection, taken by a holder that never gives it
    back until the test does."""
    backend.pool.open()
    backend.pool.wait()
    taken = [backend.pool.getconn()]
    yield taken
    for connection in taken:
        backend.pool.putconn(connection)


def wait_runs_out(backend: DatabaseWrapper) -> None:
    with pytest.raises(OperationalError):
        backend.ensure_connection()


ENDS_WORKER = [mock.call(os.getpid(), signal.SIGTERM)]


def test_the_settings_use_the_watched_backend():
    assert type(connections[DEFAULT_DB_ALIAS]) is DatabaseWrapper


@pytest.mark.usefixtures("watch", "held")
def test_a_pool_that_hands_out_nothing_while_the_database_answers_ends_the_worker(
    backend, kill, caplog
):
    # The first wait finds the database answering: one more wait, begun
    # after that, must run out too.
    wait_runs_out(backend)
    assert kill.call_args_list == []

    wait_runs_out(backend)

    assert kill.call_args_list == ENDS_WORKER
    # What the production log line carries: the pool's only connection
    # held, none free.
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
            "stuck_seconds" in line,
        )
        for line in logged
    ] == [("WARNING", 1, 0, False), ("ERROR", 1, 0, True)]


@pytest.mark.usefixtures("watch")
def test_a_database_that_is_away_ends_no_worker(kill):
    with open_backend(connection_class=RefusedServer) as backend:
        for _ in range(3):
            wait_runs_out(backend)

    assert kill.call_args_list == []


@pytest.mark.usefixtures("watch")
def test_a_connection_handed_out_between_two_waits_starts_over(
    backend, held, kill
):
    wait_runs_out(backend)
    # The pool recovers, as after a database restart: what the first wait
    # saw no longer counts.
    backend.pool.putconn(held.pop())
    backend.ensure_connection()
    backend.close()
    held.append(backend.pool.getconn())

    wait_runs_out(backend)
    assert kill.call_args_list == []

    wait_runs_out(backend)
    assert kill.call_args_list == ENDS_WORKER


@pytest.mark.usefixtures("held")
def test_a_process_that_is_not_a_server_worker_is_never_ended(backend, kill):
    with mock.patch.object(pool_watch, "watch", pool_watch.PoolWatch()):
        for _ in range(3):
            wait_runs_out(backend)

    assert kill.call_args_list == []
