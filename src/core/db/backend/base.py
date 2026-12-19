"""django-tenants' PostgreSQL backend, watched (``core.db.pool_watch``).

Every connection a process takes from its pool comes through
``get_new_connection`` (requests, WebSocket consumers and the health check
alike, before Django wraps the pool's error into its own), and goes back
through ``_close``, the only place Django returns one to the pool.
"""

from __future__ import annotations

import logging
import math
import threading

import psycopg
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django_tenants.postgresql_backend import base
from psycopg_pool import PoolTimeout

from core.db import pool_watch

logger = logging.getLogger(__name__)


class DatabaseWrapper(base.DatabaseWrapper):
    def get_new_connection(self, conn_params):
        pool = self.pool
        if pool is None:
            return super().get_new_connection(conn_params)
        try:
            connection = super().get_new_connection(conn_params)
        except PoolTimeout:
            try:
                pool_watch.watch.wait_ran_out(
                    pool,
                    pool.get_stats,
                    lambda: _database_answers(
                        pool.connection_class, conn_params
                    ),
                )
            except Exception:
                logger.exception("The connection pool watch failed.")
            raise
        pool_watch.watch.handed_out(pool, connection)
        return connection

    def _close(self):
        connection = self.connection
        pool = self.pool
        # putconn can hand this connection to a waiter before it returns.
        if pool is not None and connection is not None:
            pool_watch.watch.given_back(pool, connection)
        return super()._close()


# A timed-out probe may outlive the watch's check. Share its slot across
# every backend and pool in this process.
_probe_lock = threading.Lock()
_probe_thread: threading.Thread | None = None


def _database_answers(
    connection_class: type[psycopg.Connection], conn_params
) -> bool:
    """Whether the database accepts a connection made beside the pool, the
    way the pool makes one.

    The caller waits at most ``connect_timeout`` plus the server's
    ``statement_timeout``. TCP keepalives and ``tcp_user_timeout`` use the
    server's own settings (``DB_TCP_KEEPALIVES_*``) for a lost network or
    server. A stopped backend whose kernel still acknowledges TCP can
    outlive both limits. No other probe starts until that thread exits.
    """
    global _probe_thread

    answered = False
    failure = None

    def probe() -> None:
        nonlocal answered, failure
        try:
            answered = _run_probe(connection_class, conn_params)
        except Exception as exc:
            # Let the backend log unexpected failures on the calling thread.
            failure = exc

    with _probe_lock:
        if _probe_thread is not None and _probe_thread.is_alive():
            return False
        timeout = conn_params.get("connect_timeout")
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ImproperlyConfigured(
                "Set DATABASES OPTIONS connect_timeout to a finite positive "
                "number of seconds for the pool watch."
            )
        deadline = timeout + settings.DB_STATEMENT_TIMEOUT_MS / 1000
        thread = threading.Thread(
            target=probe, name="pool-watch-probe", daemon=True
        )
        thread.start()
        _probe_thread = thread

    thread.join(deadline)
    if thread.is_alive():
        logger.error(
            "The pool watch probe exceeded its %g s deadline.", deadline
        )
        return False
    if failure is not None:
        raise failure
    return answered


def _run_probe(connection_class: type[psycopg.Connection], conn_params) -> bool:
    gives_up_after = (
        settings.DB_TCP_KEEPALIVES_IDLE
        + settings.DB_TCP_KEEPALIVES_INTERVAL * settings.DB_TCP_KEEPALIVES_COUNT
    )
    try:
        with connection_class.connect(
            **conn_params,
            keepalives_idle=settings.DB_TCP_KEEPALIVES_IDLE,
            keepalives_interval=settings.DB_TCP_KEEPALIVES_INTERVAL,
            keepalives_count=settings.DB_TCP_KEEPALIVES_COUNT,
            tcp_user_timeout=gives_up_after * 1000,
        ) as probe:
            probe.execute("SELECT 1")
    except psycopg.Error:
        return False
    return True
