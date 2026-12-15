"""A request waiting for a connection gets one once the database is back.

The pool retries with a doubling wait and, at ``reconnect_timeout``, stops
until a new request asks. With its defaults a request that waits through a
restart can time out while the server already answers. The test database runs
without the pool (``tests/conftest.py``), so this opens one with the options
the deployed settings give it.
"""

from __future__ import annotations

import time

import psycopg
import pytest
from django.db import connection
from psycopg_pool import ConnectionPool

from settings import database

pytestmark = pytest.mark.django_db

# With the pool's defaults the attempts come at about 1 s, 3 s, 7 s and 15 s
# (each wait up to 10% off), so a database back at 8 s is found at 13.5 s at
# the earliest.
DATABASE_AWAY_SECONDS = 8
FOUND_WITHIN_SECONDS = 3


def test_a_lone_request_waiting_through_an_outage_is_served():
    back_at = time.monotonic() + DATABASE_AWAY_SECONDS

    class RestartingServer(psycopg.Connection):
        @classmethod
        def connect(cls, *args, **kwargs):
            if time.monotonic() < back_at:
                raise psycopg.OperationalError("the database is restarting")
            return super().connect(*args, **kwargs)

    with (
        ConnectionPool(
            kwargs=connection.get_connection_params(),
            connection_class=RestartingServer,
            **database._db_options["pool"],
        ) as pool,
        pool.connection(timeout=DATABASE_AWAY_SECONDS * 2) as session,
    ):
        served_at = time.monotonic()
        answer = session.execute("SELECT 1").fetchone()

    assert answer == (1,)
    assert 0 <= served_at - back_at < FOUND_WITHIN_SECONDS
