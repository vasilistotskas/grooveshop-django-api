"""django-tenants' PostgreSQL backend, watched (``core.db.pool_watch``).

Every connection a process takes from its pool comes through
``get_new_connection``: requests, WebSocket consumers and the health check
alike, before Django wraps the pool's error into its own.
"""

from __future__ import annotations

import time

import psycopg
from django_tenants.postgresql_backend import base
from psycopg_pool import PoolTimeout

from core.db import pool_watch


class DatabaseWrapper(base.DatabaseWrapper):
    def get_new_connection(self, conn_params):
        pool = self.pool
        if pool is None:
            return super().get_new_connection(conn_params)
        waited_from = time.monotonic()
        try:
            connection = super().get_new_connection(conn_params)
        except PoolTimeout:
            pool_watch.watch.wait_ran_out(
                waited_from,
                lambda: _database_answers(pool.connection_class, conn_params),
                pool.get_stats(),
            )
            raise
        pool_watch.watch.handed_out()
        return connection


def _database_answers(
    connection_class: type[psycopg.Connection], conn_params
) -> bool:
    """Whether the database accepts a connection made beside the pool, the
    way the pool makes one."""
    try:
        with connection_class.connect(**conn_params) as probe:
            probe.execute("SELECT 1")
    except psycopg.Error:
        return False
    return True
