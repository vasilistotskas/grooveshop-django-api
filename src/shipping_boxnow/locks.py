"""One writer at a time on a store's locker table.

``BoxNowLocker`` has several writers per store: the daily partner sync
(``BoxNowService.sync_lockers``, which a missing locker on an order and an
operator's button also run) and the catalogue (``catalogue.apply_catalogues``,
hourly and at the end of every sync). Each writes many rows in one
transaction, in an order of its own, so two that overlap lock the same rows
in different orders and PostgreSQL kills one of them as a deadlock
(production: the 02:00 sync and the hourly catalogue, five nights of seven,
django #896). Every write transaction takes this lock first, so the second
one waits for the first to commit instead.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

from django.db import connection, transaction

from core.db.locks import held_across_calls


@contextmanager
def writing_lockers() -> Generator[None]:
    """A transaction that writes this store's lockers after any other.

    The lock is the transaction's (``held_across_calls`` inside an atomic
    block) and keyed by the schema, as advisory locks are per database.
    A waiter gives up at the connection's ``lock_timeout`` or
    ``statement_timeout`` (``LockWaitRanOut``). A sync holds it for one
    batch, the catalogue for one country's changed lockers (the whole
    network the first time a store applies it), an admin bulk delete for
    its selection.
    """
    with (
        transaction.atomic(),
        held_across_calls(
            f"{connection.schema_name}:shipping_boxnow.boxnowlocker"
        ),
    ):
        yield
