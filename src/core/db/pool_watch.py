"""Ends a server worker whose connection pool has leaked every connection.

Each worker process has its own pool. When requests take connections and
never give them back (15 December 2026: connections lost by requests the
client dropped), the pool ends up with every connection out and none
coming back, each request waits ``DB_POOL_TIMEOUT`` and fails, and the
worker stays in service: the readiness probe needs no database on purpose,
so a database restart cannot take every pod out at once. The probe cannot
tell this worker apart either: a pod runs several workers on one socket,
and the kubelet's request reaches whichever accepts it.

So the worker decides for itself, and it looks for a leak, not for an empty
pool: a pool can be empty because it is busy (a pile-up behind a lock),
and ending busy workers would end every worker of every pod at once. The
backend records when each connection is handed out and forgets it when it
goes back (``core.db.backend``), and a connection out longer than
``DB_POOL_LEAK_SECONDS`` is taken for leaked. The settings keep the bound
above ``statement_timeout``, so one running statement never reaches it.
That timeout limits one statement, not a request: a request that holds
one connection longer than the bound, across many short queries or a slow
call to another service, counts as a leak. So the watch tells a busy pool
from a leak only while requests hold a connection for less than the bound.

When a wait runs out, the worker checks that the pool has no connection
free and that every connection it may open has been out longer than the
bound. If so, it opens one connection beside the pool, the way the pool
makes one. It waits up to the connection timeout plus the statement
timeout and skips further probes while that one still runs. If the
database answers in time and the pool is still in that state,
the worker logs an ERROR and sends itself SIGTERM. Gunicorn starts a new
worker with a new pool. If the database refuses the connection, a new
process would fare no better. The worker stays in service.

The SIGTERM does not wait for every running request. Uvicorn stops taking
new ones at once and waits for those running, but it sends the gunicorn
master no heartbeat while it waits, so the master aborts the worker
(SIGABRT) once its ``timeout`` has passed since the last heartbeat: 30 to
60 seconds after the SIGTERM, ending whatever still runs.

After a database restart the pool's connections are new, so none is near
the bound. Only a gunicorn worker ends itself (``gunicorn.conf.py``): a
Celery process or a command has no server to replace it, and the watch
does nothing there.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
import weakref
from collections import defaultdict
from collections.abc import Callable

from django.conf import settings

logger = logging.getLogger(__name__)


class PoolWatch:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ends_worker = False
        # A collected connection frees its session, but the pool never
        # gets its slot back. Keep the timestamp even after the ref dies.
        self._out: defaultdict[object, dict[weakref.ref[object], float]] = (
            defaultdict(dict)
        )
        self._checking = False
        self._ending = False

    def end_worker_when_stuck(self) -> None:
        """Called once in each gunicorn worker, after it loaded the app."""
        self._ends_worker = True

    def handed_out(self, pool: object, connection: object) -> None:
        if not self._ends_worker:
            return
        with self._lock:
            self._out[pool][weakref.ref(connection)] = time.monotonic()

    def given_back(self, pool: object, connection: object) -> None:
        if not self._ends_worker:
            return
        with self._lock:
            self._out[pool].pop(weakref.ref(connection), None)

    def wait_ran_out(
        self,
        pool: object,
        pool_stats: Callable[[], dict[str, int]],
        database_answers: Callable[[], bool],
    ) -> None:
        """A request waited for a connection of ``pool`` and got none."""
        with self._lock:
            if not self._ends_worker or self._checking or self._ending:
                return
            if not self._leaked(pool, pool_stats()):
                return
            self._checking = True
        answers = False
        try:
            answers = database_answers()
        finally:
            with self._lock:
                self._checking = False
                stats = pool_stats()
                # Checked again: a connection given back or handed out
                # while the check ran means the pool is not stuck.
                ends = answers and self._leaked(pool, stats)
                if ends:
                    self._ending = True
        if not ends:
            return
        try:
            logger.error(
                "Ending this worker: every connection of its pool has been out "
                "longer than DB_POOL_LEAK_SECONDS while the database answers.",
                extra={"fields": {"pool": stats}},
            )
        finally:
            os.kill(os.getpid(), signal.SIGTERM)

    def _leaked(self, pool: object, stats: dict[str, int]) -> bool:
        """No connection free, and as many connections out longer than the
        bound as the pool may open: the pool cannot hand out anything until
        one of them comes back."""
        oldest_allowed = time.monotonic() - settings.DB_POOL_LEAK_SECONDS
        leaked = sum(
            handed_out_at < oldest_allowed
            for handed_out_at in self._out[pool].values()
        )
        return stats["pool_available"] == 0 and leaked >= stats["pool_max"]


watch = PoolWatch()
