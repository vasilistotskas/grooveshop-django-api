"""Row locks taken before the rows that lead to them."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Model, QuerySet


def lock_parents[ParentT: Model](
    parents: QuerySet[ParentT],
    named_by: QuerySet[Any, Any],
    *others: int,
    no_key: bool = False,
) -> None:
    """Lock the rows of *parents* that *named_by* names (the foreign key of the
    children a caller is about to lock, ``values_list(..., flat=True)``), and
    those of *others*, lowest pk first. Call inside ``transaction.atomic()``.
    With *no_key*, a new row that points at one of them does not wait.

    Which parents they are is read before any is locked, and a child can move
    to another one while this waits. Parents are only ever locked together, in
    one order, so the locks it has are then given back (a rollback to a
    savepoint releases what was locked since) and all are taken anew.
    """
    while True:
        before = transaction.savepoint_create()
        named = set(named_by.all())
        list(
            parents.select_for_update(no_key=no_key)
            .filter(pk__in=named.union(others))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if named.issuperset(named_by.all()):
            transaction.savepoint_commit(before)
            return
        transaction.savepoint_rollback(before)
