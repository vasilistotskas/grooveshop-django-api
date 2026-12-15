"""A request waiting for a connection gets one once the database is back.

The pool retries with a doubling wait and, at ``reconnect_timeout``, stops
until a new request asks. With its defaults a request that waits through a
restart can time out while the server already answers. The test database runs
without the pool (``tests/conftest.py``), so this opens one with the options
the deployed settings give it.
"""

from __future__ import annotations

import time
from contextlib import ExitStack

import psycopg
import pytest
from django.db import connection
from psycopg_pool import ConnectionPool

from settings import database

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not database.DB_POOL_ENABLED, reason="the pool is switched off"
    ),
]

FOUND_WITHIN_SECONDS = 3


@pytest.mark.parametrize(
    ("held", "away"),
    [
        # Nobody holds a connection. With the pool's defaults the attempts
        # come at about 1 s, 3 s, 7 s and 15 s (each wait up to 10% off), so a
        # database back at 8 s is found at 13.5 s at the earliest.
        (0, 8),
        # Slow requests hold as many as the pool keeps open at least, so it
        # never counts itself below its minimum. The first series of attempts
        # is over when the database comes back.
        (database.DB_POOL_MIN_SIZE, 6),
    ],
)
def test_a_request_waiting_through_an_outage_is_served(held, away):
    away_from = away_until = 0.0

    class RestartingServer(psycopg.Connection):
        @classmethod
        def connect(cls, *args, **kwargs):
            if away_from <= time.monotonic() < away_until:
                raise psycopg.OperationalError("the database is restarting")
            return super().connect(*args, **kwargs)

    if not held:
        away_from = time.monotonic()
        away_until = away_from + away
    with (
        ConnectionPool(
            kwargs=connection.get_connection_params(),
            connection_class=RestartingServer,
            **database._db_options["pool"],
        ) as pool,
        ExitStack() as others,
    ):
        if held:
            # Full before any is taken, or the pool grows to serve the others.
            pool.wait()
        for _ in range(held):
            others.enter_context(pool.connection())
        if held:
            away_from = time.monotonic()
            away_until = away_from + away
        with pool.connection(timeout=away * 2) as session:
            served_at = time.monotonic()
            answer = session.execute("SELECT 1").fetchone()

    assert answer == (1,)
    assert 0 <= served_at - away_until < FOUND_WITHIN_SECONDS
