"""``record_serving_migrations`` and the preflight that judges from its record.

A deploy migrates in the PreSync hook and its pods roll only once the sync is
healthy, so what a schema has applied is not always what serves it: an attempt
that stopped half way, a hook that failed after ``migrate_schemas``, and a
rollback of the image all leave migrations applied that no serving pod has.
The PostSync hook records what serves; the preflight leaves out of the
applied set every migration of its graph the record lacks.

Each case migrates the test database back and forth inside the ``TestCase``
transaction (transactional DDL), so the worker's database ends where it began.
The real graph supplies both shapes: ``notification`` 0021 adds a column and
0022 builds a unique constraint on it in a migration of its own; ``shipping``
0027 takes a column out of state and 0028 drops it with ``contract_of`` 0027.
"""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django_tenants.utils import get_public_schema_name

from core.db.serving_migrations import Keys, read_record, use_schema
from tests.utils.migrations import migrate

NOTIFICATION_SERVES = (
    "notification",
    "0020_remove_german_translations_after_rollout",
)
NOTIFICATION_COLUMN = ("notification", "0021_dispatch_key_pushed_at")
NOTIFICATION_UNIQUE = ("notification", "0022_notification_dispatch_key_unique")
SHIPPING_SERVES = ("shipping", "0026_shipping_rate_zone_rerun")
SHIPPING_EXPAND = ("shipping", "0027_shipping_rate_country_out_of_state")
SHIPPING_CONTRACT = ("shipping", "0028_shipping_rate_drop_country_column")


def _migrate_to_the_end() -> None:
    migrate(*MigrationLoader(connection).graph.leaf_nodes())


def _record() -> str:
    out = StringIO()
    call_command("record_serving_migrations", stdout=out)
    return out.getvalue()


def _record_of_public() -> Keys | None:
    use_schema(connection, get_public_schema_name())
    try:
        return read_record(connection)
    finally:
        connection.set_schema_to_public()


def _applied_in_the_graph() -> Keys:
    loader = MigrationLoader(connection)
    return frozenset(loader.applied_migrations) & frozenset(loader.graph.nodes)


def _preflight() -> str:
    out = StringIO()
    call_command("migration_preflight", stdout=out, stderr=StringIO())
    return out.getvalue()


def _refusal() -> list[str]:
    err = StringIO()
    with pytest.raises(CommandError, match="would break the release"):
        call_command("migration_preflight", stdout=StringIO(), stderr=err)
    return err.getvalue().splitlines()


class TestTheRecord(TestCase):
    def test_it_records_what_the_schema_applied_of_the_graph(self):
        out = _record()

        assert _record_of_public() == _applied_in_the_graph()
        assert out.splitlines()[0] == (
            f"{get_public_schema_name()}: {len(_applied_in_the_graph())} "
            "recorded"
        )

    def test_a_new_record_replaces_the_one_before(self):
        _record()
        migrate(NOTIFICATION_SERVES)

        _record()

        record = _record_of_public()
        assert record == _applied_in_the_graph()
        assert NOTIFICATION_COLUMN not in record

    def test_the_preflight_writes_no_record(self):
        migrate(NOTIFICATION_SERVES)

        _preflight()

        assert _record_of_public() is None


class TestJudgedFromTheServingRelease(TestCase):
    def test_a_retry_after_a_partial_apply_passes(self):
        # The first attempt committed 0021; 0022 timed out on its lock.
        migrate(NOTIFICATION_SERVES)
        _record()
        migrate(NOTIFICATION_COLUMN)

        out = _preflight()

        assert (
            "public: 2 pending, 1 applied that the serving release does not "
            "have\n"
        ) in out
        assert out.endswith("migration preflight: safe\n")

    def test_without_a_record_what_is_applied_serves(self):
        migrate(NOTIFICATION_COLUMN)

        lines = _refusal()

        assert lines[0] == (
            "BLOCK notification.0022_notification_dispatch_key_unique: "
            "Create unique constraint notification_dispatch_key_unique on "
            "notification (concurrently when not already in a transaction; "
            "refuses existing duplicates)"
        )

    def test_a_contract_after_a_hook_that_failed_past_migrate_is_refused(self):
        # The deploy applied its expand everywhere, then a later gate of the
        # hook failed: the release before it still serves, and the next
        # commit's contract may not drop what that release reads.
        migrate(SHIPPING_SERVES)
        _record()
        _migrate_to_the_end()

        lines = _refusal()

        assert [line for line in lines if line[:6] == "BLOCK "] == [
            (
                "BLOCK shipping.0028_shipping_rate_drop_country_column: Raw "
                "SQL operation"
            )
        ]
        assert (
            "      contract_of shipping.0027_shipping_rate_country_out_of_"
            "state is pending in this same deploy; deploy the release that "
            "contains it first"
        ) in lines

    def test_a_retry_still_refuses_an_unsafe_pending_migration(self):
        migrate(
            NOTIFICATION_SERVES, ("blog", "0036_copy_seo_into_translations")
        )
        _record()
        migrate(NOTIFICATION_COLUMN)

        lines = _refusal()

        assert [line for line in lines if line[:6] == "BLOCK "] == [
            "BLOCK blog.0037_remove_shared_seo_fields: Remove field "
            f"shared_seo_{field} from blogpost"
            for field in ("description", "keywords", "title")
        ]

    def test_a_pin_reverted_to_the_release_before_records_its_graph(self):
        # The deploy committed 0021 and never finished; the pin went back to
        # the release before, whose graph has neither 0021 nor 0022, and its
        # PostSync hook recorded what serves. Then the deploy is pinned again.
        migrate(NOTIFICATION_COLUMN)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "core.management.commands.record_serving_migrations."
                "MigrationLoader",
                _loader_without(NOTIFICATION_UNIQUE, NOTIFICATION_COLUMN),
            )
            _record()

        assert NOTIFICATION_COLUMN not in _record_of_public()
        assert (
            "public: 2 pending, 1 applied that the serving release does not "
            "have\n"
        ) in _preflight()


def _loader_without(*keys: tuple[str, str]) -> type[MigrationLoader]:
    """A loader whose graph lacks ``keys``, leaves first: an older image."""

    class OlderLoader(MigrationLoader):
        def build_graph(self) -> None:
            super().build_graph()
            for key in keys:
                node = self.graph.node_map.pop(key)
                for parent in node.parents:
                    parent.children.discard(node)
                del self.graph.nodes[key]

    return OlderLoader
