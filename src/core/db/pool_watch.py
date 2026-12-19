"""Ends a server worker whose connection pool hands out nothing while the
database answers.

Each worker process has its own pool. When every connection of a pool is
held and never given back (15 December 2026: connections lost by requests
the client dropped), each request waits ``DB_POOL_TIMEOUT`` and fails, and
the worker stays in service: the readiness probe needs no database on
purpose, so a database restart cannot take every pod out at once. The probe
cannot tell this worker apart either: a pod runs several workers on one
socket, and the kubelet's request reaches whichever accepts it.

So the worker decides for itself. A wait that ran out is followed by a new
connection made beside the pool, the way the pool makes one. When the
database refuses it, the database is what is missing, every worker is in
the same state, and a new process would fare no better: nothing happens.
When it accepts, the worker waits for one more full wait to run out that
began after that moment, with no connection handed out in between, checks
the database once more, and ends itself with SIGTERM. Gunicorn starts a new
worker with a new pool, and the requests already running finish first.

After a database restart the pool connects again within seconds
(``settings.database``, ``DB_POOL_RECONNECT_TIMEOUT``), far inside one wait,
and the first connection it hands out clears what was seen. Only a gunicorn
worker ends itself (``gunicorn.conf.py``): a Celery process or a command has
no server to replace it, and the watch does nothing there.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)


class PoolWatch:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ends_worker = False
        # When the database last accepted a connection made beside the
        # pool, while the pool handed out none since.
        self._answered_at: float | None = None
        # Connections the pool has handed out. A check whose count moved
        # while it ran is stale and records nothing.
        self._handed_out = 0
        self._checking = False
        self._ending = False

    def end_worker_when_stuck(self) -> None:
        """Called once in each gunicorn worker, after it loaded the app."""
        self._ends_worker = True

    def handed_out(self) -> None:
        with self._lock:
            self._handed_out += 1
            self._answered_at = None

    def wait_ran_out(
        self,
        waited_from: float,
        database_answers: Callable[[], bool],
        pool_stats: dict[str, int],
    ) -> None:
        """A request waited from ``waited_from`` (``time.monotonic``) for a
        connection and got none."""
        with self._lock:
            if not self._ends_worker or self._checking or self._ending:
                return
            answered_at = self._answered_at
            # A wait that began before the database was seen answering
            # says nothing the first check did not.
            if answered_at is not None and waited_from < answered_at:
                return
            self._checking = True
            handed_out = self._handed_out
        answers = False
        try:
            answers = database_answers()
        finally:
            with self._lock:
                self._checking = False
                ends = self._decide(
                    answers, answered_at, handed_out, pool_stats
                )
        if ends:
            os.kill(os.getpid(), signal.SIGTERM)

    def _decide(
        self,
        answers: bool,
        answered_at: float | None,
        handed_out: int,
        pool_stats: dict[str, int],
    ) -> bool:
        """What one check found, under the lock; True ends the worker."""
        if self._handed_out != handed_out:
            return False
        if not answers:
            self._answered_at = None
            return False
        now = time.monotonic()
        if answered_at is None:
            self._answered_at = now
            logger.warning(
                "The database answers, but this worker's connection pool "
                "handed out no connection within its timeout.",
                extra={"fields": {"pool": pool_stats}},
            )
            return False
        self._ending = True
        logger.error(
            "Ending this worker: its connection pool handed out no "
            "connection for a whole wait after the database was seen "
            "answering.",
            extra={
                "fields": {
                    "pool": pool_stats,
                    "stuck_seconds": now - answered_at,
                }
            },
        )
        return True


watch = PoolWatch()
