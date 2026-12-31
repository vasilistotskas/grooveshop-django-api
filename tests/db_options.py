"""The database session options both test lanes run under.

Production sessions carry a 30 s ``statement_timeout`` and a 10 s
``idle_in_transaction_session_timeout`` (``src/settings/database.py``). A test
database must not: under load an inline EAGER task body can hold a
connection past them, and so can ``DROP DATABASE`` when the session ends,
which forces a checkpoint that syncs every file of every schema (42 s
measured with three store schemas). Either gives
``OperationalError('canceling statement due to statement timeout')``
flakes that have nothing to do with the test under inspection. A hang
still ends at the pytest level, through ``timeout`` in ``pyproject.toml``.

``synchronous_commit=off`` lets Postgres ack a COMMIT before the WAL record
is fsync'd to disk. It is crash-safe (no corruption: at most a few of the
very last commits are lost on a crash, which a throwaway test database never
needs), and it markedly cuts commit/DDL latency across the migration replay
and the per-test transaction churn. It is set per session here, so it applies
to the test database only, never to production.

``jit=off``: a test database is never analysed, so the planner can put a
query's cost far above ``jit_above_cost`` and compile it with LLVM to run it
over a handful of rows. The store's order list compiled for about 2 s a
query: its changelist test took 15.6 s, and 1.3 s without (measured
2026-12-31). JIT changes only how a plan is executed, never its result, so
production keeps PostgreSQL's default.
"""

from typing import Any

TEST_SESSION_OPTIONS = (
    "-c statement_timeout=0 -c idle_in_transaction_session_timeout=0"
    " -c synchronous_commit=off -c jit=off"
)


def with_test_session_options(options: dict[str, Any]) -> dict[str, Any]:
    """``options`` (a database's ``OPTIONS``) with the test session options."""
    return {**options, "options": TEST_SESSION_OPTIONS}
