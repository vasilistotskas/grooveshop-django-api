"""PostgreSQL and the django-tenants routing."""

import math
import socket
from contextlib import suppress
from os import getenv
from typing import cast

import psycopg
from django.core.exceptions import ImproperlyConfigured
from psycopg_pool import ConnectionPool, PoolTimeout

from settings.env import PRODUCTION_PROFILE

# Use psycopg connection pool to bound DB connections per process. Each
# process maintains a pool of <DB_POOL_MAX_SIZE> connections regardless of
# the number of threads opened by the ASGI handler. Without this, asgiref's
# per-request ThreadPoolExecutor leaks Django thread-local connections that
# are only released when the worker thread is GC'd, which can exhaust
# Postgres max_connections under load.
DB_POOL_ENABLED = getenv("DB_POOL_ENABLED", "True") == "True"
DB_POOL_MIN_SIZE = int(getenv("DB_POOL_MIN_SIZE", "2"))
DB_POOL_MAX_SIZE = int(getenv("DB_POOL_MAX_SIZE", "8"))
DB_POOL_TIMEOUT = float(getenv("DB_POOL_TIMEOUT", "10"))
# How long one series of reconnection attempts lasts after the database went
# away. The pool doubles the wait between two attempts (1 s, 2 s, 4 s, ...)
# until the series ends, so this caps the wait: 5 s means 2 s at most. With
# the pool's own 300 s a database that was away for 35 s went unnoticed for
# another 25 s, while requests failed. When a series ends the pool stops
# trying until a new request asks, which leaves the requests already waiting
# with no attempt, so ``_start_next_attempts`` starts the next one.
DB_POOL_RECONNECT_TIMEOUT = float(getenv("DB_POOL_RECONNECT_TIMEOUT", "5"))


def _start_next_attempts(pool: ConnectionPool) -> None:
    """Called by the pool when a series of attempts ended without a
    connection. ``check`` starts another only while the pool is below its
    minimum size, and the connections requests hold count as its size, broken
    or not: two slow requests would leave everyone behind them waiting for
    nothing. Asking for a connection is what makes the pool grow."""
    pool.check()
    if pool.get_stats()["requests_waiting"]:
        with suppress(PoolTimeout), pool.connection(timeout=0.01):
            pass


# How long the check of an idle connection waits for a server that
# acknowledges nothing, before the connection is taken for lost. The kernel
# takes whole milliseconds, and reads 0 as no limit of ours.
DB_POOL_CHECK_TIMEOUT = float(getenv("DB_POOL_CHECK_TIMEOUT", "3"))
if DB_POOL_ENABLED:
    if not 0.001 <= DB_POOL_CHECK_TIMEOUT < DB_POOL_TIMEOUT:
        raise ImproperlyConfigured(
            f"DB_POOL_CHECK_TIMEOUT={DB_POOL_CHECK_TIMEOUT:g} must be at "
            "least 0.001 and below DB_POOL_TIMEOUT "
            f"({DB_POOL_TIMEOUT:g} s): a request that finds a lost connection "
            "needs time left to get a new one."
        )
    if not hasattr(socket, "TCP_USER_TIMEOUT"):
        raise ImproperlyConfigured(
            "The connection pool checks its connections under "
            "TCP_USER_TIMEOUT, which this system does not have (only Linux "
            "does): set DB_POOL_ENABLED=False."
        )


def _check_idle_connection(connection: psycopg.Connection) -> None:
    """Called by the pool before it hands out a connection.

    One lost connection almost always means that the server went away, and
    every other idle connection with it. The pool alone finds them one by one
    and waits longer after each (0, 1, 2, 4 s, ...), so five of them use up
    the 10 s of ``DB_POOL_TIMEOUT``: a process that was idle while the
    database moved failed its first request, minutes after the database was
    back (#1517).
    ``drain`` replaces them all at once. Where only that session had ended, or
    where the last lost ones are found after new ones came, it replaces good
    connections too: a few connects more, and no request waits for them.

    A server that vanished without closing its connections leaves the check
    waiting for the limits of ``DB_CLIENT_TCP_OPTIONS``, about 60 s, which the
    pool's own timeout does not cut. So the check runs under a shorter
    ``TCP_USER_TIMEOUT``. The kernel of a server that is only slow still
    acknowledges the check, so load alone never empties the pool."""
    try:
        with socket.fromfd(
            connection.fileno(), socket.AF_INET, socket.SOCK_STREAM
        ) as end:
            option = (socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)
            session_limit = end.getsockopt(*option)
            end.setsockopt(*option, round(DB_POOL_CHECK_TIMEOUT * 1000))
            try:
                ConnectionPool.check_connection(connection)
            finally:
                end.setsockopt(*option, session_limit)
    except psycopg.OperationalError:
        # The check is given the connection alone; the pool sets ``_pool`` on
        # it before it asks.
        cast(ConnectionPool, connection._pool).drain()
        raise


# How fast the SERVER finds out that a client is gone without having closed
# its socket (a worker's node lost, a network partition): TCP keepalives on
# each session, sent after DB_TCP_KEEPALIVES_IDLE idle seconds, every
# DB_TCP_KEEPALIVES_INTERVAL, given up after DB_TCP_KEEPALIVES_COUNT unanswered
# probes. Without them a session gets the server's own (on the cluster, a
# first probe after 900 s, then 9 more 100 s apart: about half an hour), and
# a session that holds a lock across a call to another service holds it
# that long: every lock ``core.db.locks.held_across_calls`` takes, and the
# store lock a running task takes (``tenant.celery.holding_store``). Django
# connects to PostgreSQL directly (no pooler), so the server's probes reach
# the worker's own socket. These GUCs are set per session, so they need no
# change to the server.
DB_TCP_KEEPALIVES_IDLE = int(getenv("DB_TCP_KEEPALIVES_IDLE", "30"))
DB_TCP_KEEPALIVES_INTERVAL = int(getenv("DB_TCP_KEEPALIVES_INTERVAL", "10"))
DB_TCP_KEEPALIVES_COUNT = int(getenv("DB_TCP_KEEPALIVES_COUNT", "3"))

# How fast the CLIENT finds out that the server is gone the same way, by the
# same three settings: about 60 s with the defaults. Without them a request
# whose query was on its way when the database's node disappeared waited
# until Linux gave up resending it, over 15 minutes later. The keepalives
# end a wait for the answer to a query the server had received;
# ``tcp_user_timeout`` (milliseconds) ends one for a query it never did. A
# slow query is not cut: the server's kernel acknowledges both while
# PostgreSQL works. Only a server that stops READING for that long while the
# client is still sending (``COPY ... FROM STDIN``, ``executemany``, a large
# server-bound statement) is taken for lost. Every client session has these:
# Django's (``OPTIONS`` below) and pg_dump's (``backup_database``).
DB_CLIENT_TCP_OPTIONS = {
    "keepalives_idle": DB_TCP_KEEPALIVES_IDLE,
    "keepalives_interval": DB_TCP_KEEPALIVES_INTERVAL,
    "keepalives_count": DB_TCP_KEEPALIVES_COUNT,
    "tcp_user_timeout": 1000
    * (
        DB_TCP_KEEPALIVES_IDLE
        + DB_TCP_KEEPALIVES_INTERVAL * DB_TCP_KEEPALIVES_COUNT
    ),
}

# How long a statement may run before the server cancels it.
DB_STATEMENT_TIMEOUT_MS = 30000

# The watch can tell a busy pool from a leak only for requests shorter
# than this bound (``core.db.pool_watch``). A connection held longer counts
# as leaked. The statement timeout limits one query. A request can run many.
DB_POOL_LEAK_SECONDS = float(getenv("DB_POOL_LEAK_SECONDS", "120"))
if not math.isfinite(DB_POOL_LEAK_SECONDS):
    raise ImproperlyConfigured(
        f"DB_POOL_LEAK_SECONDS={DB_POOL_LEAK_SECONDS:g} must be finite: "
        "the watch needs a time limit to detect leaked connections."
    )
if DB_POOL_LEAK_SECONDS * 1000 <= DB_STATEMENT_TIMEOUT_MS:
    raise ImproperlyConfigured(
        f"DB_POOL_LEAK_SECONDS={DB_POOL_LEAK_SECONDS:g} must be longer than "
        f"the statement timeout ({DB_STATEMENT_TIMEOUT_MS / 1000:g} s): a "
        "connection running a statement would count as leaked."
    )

# How long one statement of ``migrate`` waits for a lock before it fails
# (``core.db.migrate_command``). While an ``ALTER TABLE`` waits for the pods
# still serving to end a transaction on its table, every later query on that
# table queues behind it, so this bounds how long a deploy can hold a store's
# requests. ``DB_STATEMENT_TIMEOUT_MS`` is the only bound without it.
DB_MIGRATION_LOCK_TIMEOUT_MS = int(
    getenv("DB_MIGRATION_LOCK_TIMEOUT_MS", "3000")
)

_db_options: dict = {
    "connect_timeout": 5,
    **DB_CLIENT_TCP_OPTIONS,
    "options": (
        f"-c statement_timeout={DB_STATEMENT_TIMEOUT_MS}"
        " -c idle_in_transaction_session_timeout=10000"
        f" -c tcp_keepalives_idle={DB_TCP_KEEPALIVES_IDLE}"
        f" -c tcp_keepalives_interval={DB_TCP_KEEPALIVES_INTERVAL}"
        f" -c tcp_keepalives_count={DB_TCP_KEEPALIVES_COUNT}"
    ),
    # Enforce TLS to Postgres in production ('require' rejects an
    # unencrypted connection); dev/ci default to 'prefer' since local
    # Postgres usually has no server cert (G0362).
    "sslmode": getenv(
        "DB_SSLMODE",
        "require" if PRODUCTION_PROFILE else "prefer",
    ),
}
if DB_POOL_ENABLED:
    _db_options["pool"] = {
        "min_size": DB_POOL_MIN_SIZE,
        "max_size": DB_POOL_MAX_SIZE,
        "timeout": DB_POOL_TIMEOUT,
        "check": _check_idle_connection,
        "reconnect_timeout": DB_POOL_RECONNECT_TIMEOUT,
        "reconnect_failed": _start_next_attempts,
    }

DB_PASSWORD = getenv("DB_PASSWORD", "postgres")
if DB_PASSWORD == "postgres" and PRODUCTION_PROFILE:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "DB_PASSWORD must be set in production "
        "(current value is the insecure default 'postgres')."
    )
# ``require`` above is only the default: an explicit DB_SSLMODE would
# otherwise quietly downgrade the production profile to cleartext. These
# are the libpq modes that refuse an unencrypted connection.
_DB_TLS_SSLMODES = {"require", "verify-ca", "verify-full"}
if PRODUCTION_PROFILE and _db_options["sslmode"] not in _DB_TLS_SSLMODES:
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        f"DB_SSLMODE={_db_options['sslmode']!r} allows an unencrypted "
        "database connection; production needs one of "
        f"{', '.join(sorted(_DB_TLS_SSLMODES))}."
    )

DATABASES = {
    "default": {
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_HEALTH_CHECKS": True,
        # When OPTIONS["pool"] is set, the pool manages connection
        # lifetimes itself; Django requires CONN_MAX_AGE == 0 in this
        # mode (raises ImproperlyConfigured otherwise).
        "CONN_MAX_AGE": 0 if DB_POOL_ENABLED else 600,
        "TIME_ZONE": getenv("TIME_ZONE", "Europe/Athens"),
        "ENGINE": "core.db.backend",
        "HOST": getenv("DB_HOST", "db"),
        "NAME": getenv("DB_NAME", "postgres"),
        "USER": getenv("DB_USER", "postgres"),
        "PASSWORD": DB_PASSWORD,
        "PORT": getenv("DB_PORT", "5432"),
        "OPTIONS": _db_options,
    },
}

DATABASE_ROUTERS = ["django_tenants.routers.TenantSyncRouter"]
TENANT_MODEL = "tenant.Tenant"
TENANT_DOMAIN_MODEL = "tenant.TenantDomain"
# Checks each migration's deferred foreign keys when it ends, so a store
# provisioned inside one transaction migrates as a deploy does
# (``src/core/db/migrate_command.py``).
TENANT_BASE_MIGRATE_COMMAND = "core.db.migrate_command.Command"
PUBLIC_SCHEMA_URLCONF = "tenant.urls_public"
# django-tenants >= 3.14 issues ``SET search_path`` before EVERY cursor
# unless this flag caches it per connection (one extra round-trip per
# query otherwise). Safe since 4.0: the cache is invalidated on
# set_tenant/set_schema, on rollback() and close(), AND on a savepoint
# rollback (django-tenants#1263). PostgreSQL reverts the search_path on a
# savepoint rollback, so on 3.x a cached path could outlive it and the
# connection read another schema's rows. Keep the pin at >=4.0.
TENANT_LIMIT_SET_CALLS = True
