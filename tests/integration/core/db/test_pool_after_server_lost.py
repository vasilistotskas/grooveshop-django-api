"""A process that was idle while the database moved serves its first request.

The pool finds a lost connection only when a request asks for one, and it
waits longer after each it finds (0, 1, 2, 4 s, ...), so five used up the
request's 10 s with the server long back (#1517). The test database runs
without the pool (``tests/conftest.py``), so these open one with the options
the deployed settings give it.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import psycopg
import pytest
from django.conf import settings as django_settings
from django.db import connection
from psycopg_pool import ConnectionPool

from settings import database

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not database.DB_POOL_ENABLED, reason="the pool is switched off"
    ),
]

# A limit for a database that does not answer, never waited out by one that
# does. Below the 3 s the pool alone spends on its first four lost connections.
SERVED_WITHIN = 2
ENDS_WITHIN_MS = 10000


def pool_of(connection_class=psycopg.Connection) -> ConnectionPool:
    return ConnectionPool(
        kwargs={**connection.get_connection_params(), "autocommit": True},
        connection_class=connection_class,
        **database._db_options["pool"],
    )


def fill(pool: ConnectionPool) -> set[int]:
    """Every connection the pool may open, idle in it: their server pids."""
    with ExitStack() as held:
        return {
            held.enter_context(pool.connection()).info.backend_pid
            for _ in range(pool.max_size)
        }


def test_the_first_request_after_the_server_was_replaced_is_served():
    with pool_of() as pool:
        lost = fill(pool)
        with psycopg.connect(
            **connection.get_connection_params(), autocommit=True
        ) as admin:
            ended = admin.execute(
                "SELECT pid, pg_terminate_backend(pid, %s)"
                " FROM unnest(%s::int[]) AS pid",
                [ENDS_WITHIN_MS, list(lost)],
            ).fetchall()

        with pool.connection(timeout=SERVED_WITHIN) as session:
            answer = session.execute("SELECT 1").fetchone()

        replaced = fill(pool)

    assert dict(ended) == dict.fromkeys(lost, True)
    assert answer == (1,)
    assert (len(replaced), replaced & lost) == (
        database.DB_POOL_MAX_SIZE,
        set(),
    )


def test_the_check_gives_up_on_a_silent_server_before_the_request_does():
    limits = []

    def limit(session: psycopg.Connection) -> int:
        with socket.fromfd(
            session.fileno(), socket.AF_INET, socket.SOCK_STREAM
        ) as end:
            return end.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)

    class Session(psycopg.Connection):
        def execute(self, *args, **kwargs):
            limits.append(limit(self))
            return super().execute(*args, **kwargs)

    with pool_of(Session) as pool, pool.connection() as session:
        session.execute("SELECT 1")

    # The check's own query, then the request's.
    assert limits == [3000, 60000]


def last_line_of_loading(code: str = "", **env: str) -> list[str]:
    """What the settings say when a new process loads them, after *code*:
    nothing, or the last line of the refusal."""
    loaded = subprocess.run(
        [sys.executable, "-c", f"{code}\nimport settings.database"],
        cwd=django_settings.BASE_DIR,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(django_settings.BASE_DIR) / "src"),
            "DB_POOL_ENABLED": "True",
            "DB_POOL_TIMEOUT": "10",
            # CI sets FORCE_COLOR, which colours the traceback's last line;
            # PYTHON_COLORS outranks it.
            "PYTHON_COLORS": "0",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    lines = loaded.stderr.strip().splitlines()[-1:]
    assert bool(lines) == (loaded.returncode != 0)
    return lines


@pytest.mark.parametrize(
    ("seconds", "accepted"),
    [
        ("0", False),
        ("0.0004", False),
        ("0.5", True),
        ("9", True),
        ("10", False),
        ("nan", False),
    ],
)
def test_the_settings_refuse_a_check_as_long_as_the_requests_wait(
    seconds, accepted
):
    refusal = (
        "django.core.exceptions.ImproperlyConfigured: "
        f"DB_POOL_CHECK_TIMEOUT={seconds} must be at least 0.001 and below "
        "DB_POOL_TIMEOUT (10 s): a request that finds a lost connection needs "
        "time left to get a new one."
    )
    assert last_line_of_loading(DB_POOL_CHECK_TIMEOUT=seconds) == (
        [] if accepted else [refusal]
    )


@pytest.mark.parametrize("enabled", ["True", "False"])
def test_the_pool_needs_a_system_that_can_limit_the_check(enabled):
    refusal = (
        "django.core.exceptions.ImproperlyConfigured: The connection pool "
        "checks its connections under TCP_USER_TIMEOUT, which this system "
        "does not have (only Linux does): set DB_POOL_ENABLED=False."
    )
    assert last_line_of_loading(
        "import socket\ndel socket.TCP_USER_TIMEOUT",
        DB_POOL_ENABLED=enabled,
        # Too short for the check; only the pool minds.
        **({} if enabled == "True" else {"DB_POOL_TIMEOUT": "2"}),
    ) == ([refusal] if enabled == "True" else [])
