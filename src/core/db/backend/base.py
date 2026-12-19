"""django-tenants' PostgreSQL backend, watched (``core.db.pool_watch``).

Every connection a process takes from its pool comes through
``get_new_connection`` (requests, WebSocket consumers and the health check
alike, before Django wraps the pool's error into its own), and goes back
through ``_close``, the only place Django returns one to the pool.
"""

from __future__ import annotations

import logging

import psycopg
from django.conf import settings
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


def _database_answers(
    connection_class: type[psycopg.Connection], conn_params
) -> bool:
    """Whether the database accepts a connection made beside the pool, the
    way the pool makes one.

    Bounded at every step, or one hung check would stop the watch for good:
    ``connect_timeout`` while connecting, the server's ``statement_timeout``
    while it runs the query, and, when the network or the server is lost,
    TCP keepalives and ``tcp_user_timeout`` on the socket, with the numbers
    the server uses for its own side of each session
    (``DB_TCP_KEEPALIVES_*``).
    """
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
