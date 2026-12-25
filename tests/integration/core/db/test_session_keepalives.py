"""Each side of a session finds out that the other is gone.

The server's side: a session can hold an advisory lock across a call to another service (the
delivery lock of an email, a running task's store lock). If its client's
node is lost, nothing closes the socket, and the server holds the lock for
as long as it takes to notice: about half an hour with the server's own
probes, unless the session sets its own TCP keepalives. The test database's options are its
own (``tests/conftest.py``), so this opens a session with the options the
deployed settings give every connection.

The client's side: a request whose query was on its way when the server's
node was lost waits for as long as Linux resends it, over 15 minutes, unless
the client's own socket has limits.
"""

from __future__ import annotations

import socket

import psycopg
import pytest
from django.db import connection

from settings import database
from tenant import celery as tenant_celery

pytestmark = pytest.mark.django_db

KEEPALIVES = (
    "tcp_keepalives_idle",
    "tcp_keepalives_interval",
    "tcp_keepalives_count",
)


def test_a_deployed_session_sets_its_tcp_keepalives():
    params = connection.get_connection_params()
    params["options"] = database._db_options["options"]

    with psycopg.connect(**params) as session:
        applied = dict(
            session.execute(
                "SELECT name, setting FROM pg_settings WHERE name = ANY(%s)",
                [list(KEEPALIVES)],
            ).fetchall()
        )

    assert applied == {
        "tcp_keepalives_idle": str(database.DB_TCP_KEEPALIVES_IDLE),
        "tcp_keepalives_interval": str(database.DB_TCP_KEEPALIVES_INTERVAL),
        "tcp_keepalives_count": str(database.DB_TCP_KEEPALIVES_COUNT),
    }


# The defaults: probes from 30 s, 10 s apart, 3 of them, and 60 s in all.
CLIENT_LIMITS = {
    "SO_KEEPALIVE": 1,
    "TCP_KEEPIDLE": 30,
    "TCP_KEEPINTVL": 10,
    "TCP_KEEPCNT": 3,
    "TCP_USER_TIMEOUT": 60000,
}


def client_limits(session: psycopg.Connection) -> dict[str, int]:
    """What the kernel holds for the client's end of the session."""
    with socket.socket(fileno=session.fileno()) as end:
        try:
            return {
                name: end.getsockopt(
                    socket.SOL_SOCKET
                    if name.startswith("SO_")
                    else socket.IPPROTO_TCP,
                    getattr(socket, name),
                )
                for name in CLIENT_LIMITS
            }
        finally:
            # The descriptor is the session's to close.
            end.detach()


def test_djangos_session_gives_up_on_a_lost_server():
    connection.ensure_connection()

    assert client_limits(connection.connection) == CLIENT_LIMITS


@pytest.mark.django_db(transaction=True)
def test_a_running_tasks_store_lock_gives_up_on_a_lost_server(monkeypatch):
    opened = []
    connect = psycopg.connect

    def keep(**params):
        opened.append(connect(**params))
        return opened[-1]

    monkeypatch.setattr(tenant_celery.psycopg, "connect", keep)
    with tenant_celery.holding_store("public"):
        limits = [client_limits(session) for session in opened]

    assert limits == [CLIENT_LIMITS]
