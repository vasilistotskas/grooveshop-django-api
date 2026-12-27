"""``AddIndexAdaptively`` builds the index the model describes, every part of
it, as ``pg_indexes`` shows it: inside a transaction (a store being
provisioned) and outside one (the PreSync job), where it is ``CONCURRENTLY``.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.apps import apps as global_apps
from django.contrib.postgres.indexes import BTreeIndex, GinIndex
from django.db import connection, models
from django.db.migrations.state import ProjectState
from django.db.models.functions import Lower
from django.test.utils import CaptureQueriesContext

from core.db.migration_operations import AddIndexAdaptively

NAME = "probe_parts_ix"

#: Each part an index can have, and what follows ``USING`` in its definition.
_PARTS = [
    pytest.param(
        models.Index(fields=["-created_at", "id"], name=NAME),
        "btree (created_at DESC, id)",
        id="order",
    ),
    pytest.param(
        BTreeIndex(
            fields=["updated_at"],
            condition=models.Q(shipped_at__isnull=False),
            name=NAME,
        ),
        "btree (updated_at) WHERE (shipped_at IS NOT NULL)",
        id="condition",
    ),
    pytest.param(
        models.Index(
            fields=["city"],
            condition=models.Q(city__startswith="100%"),
            name=NAME,
        ),
        "btree (city) WHERE ((city)::text ~~ '100\\%%'::text)",
        id="percent sign",
    ),
    pytest.param(
        BTreeIndex(fields=["created_at"], include=["status"], name=NAME),
        "btree (created_at) INCLUDE (status)",
        id="include",
    ),
    pytest.param(
        models.Index(
            fields=["city"], opclasses=["varchar_pattern_ops"], name=NAME
        ),
        "btree (city varchar_pattern_ops)",
        id="operator class",
    ),
    pytest.param(
        models.Index(Lower("city").desc(), name=NAME),
        "btree (lower((city)::text) DESC)",
        id="expression",
    ),
    pytest.param(
        GinIndex(fields=["metadata"], fastupdate=False, name=NAME),
        "gin (metadata) WITH (fastupdate=off)",
        id="method and its options",
    ),
    pytest.param(
        models.Index(fields=["user"], name=NAME),
        "btree (user_id)",
        id="the column of a relation",
    ),
]


def _definition(name: str) -> str | None:
    """What follows ``USING`` in the definition of the index *name*."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexdef FROM pg_indexes "
            "WHERE indexname = %s AND schemaname = current_schema()",
            [name],
        )
        row = cursor.fetchone()
    return row and row[0].split(" USING ")[1]


def _build(index: models.Index) -> list[str]:
    """Build *index* on ``order_order``; the statements that did."""
    state = ProjectState.from_apps(global_apps)
    with (
        CaptureQueriesContext(connection) as queries,
        connection.schema_editor(atomic=False) as editor,
    ):
        AddIndexAdaptively("order", index).database_forwards(
            "order", editor, state, state
        )
    return [query["sql"] for query in queries if "CREATE INDEX" in query["sql"]]


@pytest.mark.django_db
@pytest.mark.parametrize(("index", "definition"), _PARTS)
def test_every_part_is_built_in_a_transaction(index, definition):
    [statement] = _build(index)

    assert statement.startswith(f'CREATE INDEX IF NOT EXISTS "{NAME}" ')
    assert _definition(NAME) == definition
    # A second run finds it.
    _build(index)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("index", "definition"), _PARTS)
def test_every_part_is_built_outside_a_transaction(index, definition):
    try:
        [statement] = _build(index)

        assert statement.startswith(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{NAME}" '
        )
        assert _definition(NAME) == definition
        _build(index)
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {NAME}")


@pytest.mark.django_db
def test_a_statement_it_does_not_know_is_refused():
    """Before anything is written."""
    index = models.Index(fields=["city"], name=NAME)
    with (
        patch.object(
            models.Index,
            "create_sql",
            return_value=f'CREATE UNIQUE INDEX "{NAME}" ON "order_order"',
        ),
        patch("core.db.migration_operations._drop_if_invalid") as dropped,
        pytest.raises(ValueError, match="expected Django to build a CREATE"),
    ):
        _build(index)

    assert not dropped.called
    assert _definition(NAME) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "definition"),
    [
        *(
            (
                name,
                (
                    "btree (updated_at) WHERE "
                    "(mydata_cancel_unanswered_at IS NOT NULL)"
                ),
            )
            for name in (
                "invoice_open_cancel_ix",
                "credit_open_cancel_ix",
                "returnrcpt_open_cancel_ix",
            )
        ),
        ("meta_capi_m_created_cc3ee3_idx", "btree (created_at DESC)"),
    ],
)
def test_the_migrations_that_name_such_a_part_build_it(name, definition):
    assert _definition(name) == definition
