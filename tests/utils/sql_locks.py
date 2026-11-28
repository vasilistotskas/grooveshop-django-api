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
