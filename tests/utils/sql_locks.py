"""Reading row locks off the SQL a code path issues."""

from __future__ import annotations

import re


def locked_tables(sql: str) -> set[str]:
    """The tables a ``FOR UPDATE`` statement takes row locks on.

    With ``OF`` only the named ones; without it every table in the
    statement, which is how a join locks rows the query never asked for.
    """
    match = re.search(r"\bFOR UPDATE(?: OF (?P<of>[^;]+?))?\s*$", sql)
    if match is None:
        return set()
    if match.group("of"):
        return set(re.findall(r'"(\w+)"', match.group("of")))
    return set(re.findall(r'(?:FROM|JOIN) "(\w+)"', sql))


def first_lock_position(queries, table: str) -> int | None:
    """Index of the first statement that takes a row lock on *table*."""
    for position, query in enumerate(queries):
        if table in locked_tables(query["sql"]):
            return position
    return None


def document_lock_statements(queries) -> list[str]:
    """The statements that take row locks on builder documents."""
    return [
        query["sql"]
        for query in queries
        if "builder_builderdocument" in locked_tables(query["sql"])
    ]


def in_key_order(sql: str) -> bool:
    """Whether a document lock is taken in key order, the one order every
    lock on several documents uses, so two never deadlock."""
    return 'ORDER BY "builder_builderdocument"."key"' in sql
