"""Advisory locks held outside a transaction where they can be.

A task that sends something once (a mail, an event to an API) can have two
copies running at the same moment, and the check of "was it sent?" and the
send must then be one step. A row lock or a transaction-scoped lock would
need a transaction open across the call, and
``idle_in_transaction_session_timeout`` ends a transaction left idle that
long. So the lock is the session's: taken outside any transaction, released
when the block ends, and gone with the session if the process dies, which
lets the copy that waits take over: at once when the process ends, and
within about a minute when its node is lost without closing the socket
(the TCP keepalives every session sets, ``settings.database``). A reader
that must see no writer commit for a while (``migration_preflight``) holds
a shared lock the same way (``held_shared``).
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, suppress
from typing import NamedTuple

import psycopg
from django.db import Error, OperationalError, connection
from django.db.backends.base.base import BaseDatabaseWrapper
from psycopg.errors import LockNotAvailable, QueryCanceled

logger = logging.getLogger(__name__)


#: How long the server may take to answer that a statement is canceled.
CANCEL_SECONDS = 5.0


class LockWaitRanOut(OperationalError):
    """Another session held the lock for longer than this one may wait.

    Its own ``lock_timeout`` or ``statement_timeout`` ended the wait. The
    holder is still at work, so the caller's next attempt can find the work
    done: a task retries it. Raised only while taking the lock, never by the
    block it guards, so a timeout inside the block is not mistaken for one.
    """


class LockTaken(Exception):
    """Another session holds the lock, and this one was not to wait."""


class _Statements(NamedTuple):
    """One kind of advisory lock: how it is taken inside a transaction, and
    taken and released at session level."""

    in_transaction: str
    take: str
    release: str


_EXCLUSIVE_BY_NAME = _Statements(
    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
    "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
    "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
)
_IF_FREE = _Statements(
    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
    "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
    _EXCLUSIVE_BY_NAME.release,
)
_SHARED_BY_NUMBER = _Statements(
    "SELECT pg_advisory_xact_lock_shared(%s)",
    "SELECT pg_advisory_lock_shared(%s)",
    "SELECT pg_advisory_unlock_shared(%s)",
)


def _take(session: BaseDatabaseWrapper, sql: str, key: str | int) -> None:
    try:
        with session.cursor() as cursor:
            cursor.execute(sql, [key])
            # Only a statement that does not wait answers whether it has it.
            if cursor.fetchone() == (False,):
                raise LockTaken(key)
    except OperationalError as error:
        if isinstance(error.__cause__, QueryCanceled | LockNotAvailable):
            raise LockWaitRanOut(key) from error
        raise


def _end(session: BaseDatabaseWrapper) -> None:
    """End a session that cannot be used any more; the next query opens
    another. What it was at is canceled, or it would hold its locks until
    that is done."""
    if session.connection is not None:
        with suppress(psycopg.Error):
            session.connection.cancel_safe(timeout=CANCEL_SECONDS)
    session.close()


@contextmanager
def _held(
    session: BaseDatabaseWrapper, statements: _Statements, key: str | int
) -> Generator[None]:
    """Hold the lock on *key* for the block. Inside a transaction it is
    the transaction's and ends with it, so it is never left on a pooled
    connection, nor behind a statement that failed in the block. An unlock
    that fails means the session broke, or that a signal (a task's time
    limit) cut a statement of the block in the middle, and it answers nothing
    more: it is ended, and the lock goes with it."""
    if session.in_atomic_block:
        _take(session, statements.in_transaction, key)
        yield
        return
    _take(session, statements.take, key)
    try:
        yield
    finally:
        try:
            with session.cursor() as cursor:
                cursor.execute(statements.release, [key])
        except Error:
            logger.warning(
                "The session holding the lock %s broke; the lock went with it",
                key,
            )
            _end(session)


def held_across_calls(key: str) -> AbstractContextManager[None]:
    """Hold an exclusive advisory lock on *key* for the block.

    Another holder makes this wait, for at most the connection's
    ``lock_timeout`` or ``statement_timeout``: a longer wait raises
    ``LockWaitRanOut``. Advisory locks are per database, which every
    schema shares, so *key* names what it guards in a way no other store's
    key can repeat.

    Inside a transaction (a task applied eagerly, or called within one) the
    lock is the transaction's and ends with it, so it is never left on a
    pooled connection. An unlock that fails means the session broke, and
    the lock went with it.
    """
    return _held(connection, _EXCLUSIVE_BY_NAME, key)


def held_if_free(key: str) -> AbstractContextManager[None]:
    """As ``held_across_calls``, without the wait: raises ``LockTaken`` when
    another session holds the lock on *key*. For work that can come back
    later, where a wait would keep a worker from other work."""
    return _held(connection, _IF_FREE, key)


def held_shared(
    session: BaseDatabaseWrapper, key: int
) -> AbstractContextManager[None]:
    """Hold a shared advisory lock on the number *key* for the block, as
    ``held_across_calls`` holds its own: beside other shared holders, while
    no session holds it exclusive. Session-level and transaction-level
    requests for one key block each other (PostgreSQL, "Advisory Locks",
    13.3.5), so a writer's ``pg_advisory_xact_lock`` waits for it, and it
    for a writer's open transaction; a session never waits on its own
    locks."""
    return _held(session, _SHARED_BY_NUMBER, key)
