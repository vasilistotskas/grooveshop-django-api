"""``tests/migration_seed.py``: every test starts from the migrated seed.

The whole suite leans on it implicitly; these pin the moments it acts (the
end of a transactional test, a ``flush``, a reused database, new migrations
on a reused one) and the options it cannot serve, which ``tests/conftest.py``
refuses.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TransactionTestCase
from django_tenants.utils import schema_context

from shipping.models import ShippingRate
from tag.models import Tag
from tests import migration_seed
from tests.conftest import _seed_bypassing_options
from tests.utils.concurrency import in_thread

#: As long as one connection may wait for the other.
WAIT = 15


def _snapshot_count(table: str) -> int:
    schema = connection.ops.quote_name(migration_seed.SNAPSHOT_SCHEMA)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT count(*) FROM {schema}.{connection.ops.quote_name(table)}"
        )
        return cursor.fetchone()[0]


@pytest.mark.django_db
class TestRestore:
    def test_a_restore_puts_back_exactly_the_migrated_rows(self):
        seeded = _snapshot_count(ShippingRate._meta.db_table)
        assert seeded > 0, "sanity: shipping rates are seeded by a migration"
        ShippingRate.objects.all().delete()
        Tag.objects.create(active=True)

        migration_seed.restore_snapshot(connection)

        assert ShippingRate.objects.count() == seeded
        assert not Tag.objects.exists()

    def test_new_migrations_on_a_reused_database_start_from_the_snapshot(
        self,
    ):
        """What an interrupted run committed must not be copied into the
        snapshot the new migrations' ``post_migrate`` then takes."""
        Tag.objects.create(active=True)

        migration_seed._on_pre_migrate(
            sender=None, using=connection.alias, plan=[(object(), False)]
        )

        assert not Tag.objects.exists()

    @pytest.mark.parametrize("plan", [None, []])
    def test_nothing_happens_before_an_empty_plan(self, plan):
        Tag.objects.create(active=True)

        migration_seed._on_pre_migrate(
            sender=None, using=connection.alias, plan=plan
        )

        assert Tag.objects.count() == 1


class TestTheNextTestStartsFromTheSeed(TransactionTestCase):
    def test_what_a_test_committed_is_gone_when_it_ends(self):
        seeded = _snapshot_count(ShippingRate._meta.db_table)
        ShippingRate.objects.all().delete()
        Tag.objects.create(active=True)

        self._fixture_teardown()

        assert ShippingRate.objects.count() == seeded
        assert not Tag.objects.exists()

    def test_a_test_that_ends_in_another_schema_leaves_nothing(self):
        Tag.objects.create(active=True)

        with schema_context("no_such_store"):
            self._fixture_teardown()

        assert not Tag.objects.exists()

    def test_it_waits_for_a_writer_that_has_not_committed(self):
        self._it_waits_for(lambda: Tag.objects.create(active=True))

    def test_it_waits_for_a_transaction_that_has_only_read(self):
        """It may write after the look for tables that hold rows."""
        self._it_waits_for(Tag.objects.exists)

    def _it_waits_for(self, first: Callable[[], object]) -> None:
        begun, restoring = threading.Event(), threading.Event()
        failures: list[BaseException] = []

        def write_late() -> None:
            with transaction.atomic():
                first()
                begun.set()
                restoring.wait(WAIT)
                Tag.objects.create(active=True)

        writer = in_thread(write_late, failures)
        assert begun.wait(WAIT), "the other connection did not begin"
        restorer = in_thread(
            lambda: migration_seed.restore_snapshot(connection), failures
        )
        assert restorer.blocked_within(WAIT), "the restore did not wait"
        restoring.set()
        writer.finish(WAIT)
        restorer.finish(WAIT)

        assert failures == []
        assert not Tag.objects.exists()

    def test_a_flush_a_test_calls_itself_restores_the_seed(self):
        seeded = _snapshot_count(ShippingRate._meta.db_table)

        # ``flush`` restarts the sequences unless told not to, which would
        # leave them under the seeded ids for every later test.
        call_command(
            "flush", verbosity=0, interactive=False, reset_sequences=False
        )

        assert ShippingRate.objects.count() == seeded


def _item(*, marker=None, cls=None, fixturenames=()):
    return SimpleNamespace(
        get_closest_marker=lambda name: marker,
        cls=cls,
        fixturenames=list(fixturenames),
    )


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_item(marker=pytest.mark.django_db.mark), []),
        (_item(marker=pytest.mark.django_db(transaction=True).mark), []),
        (
            _item(marker=pytest.mark.django_db(reset_sequences=True).mark),
            ["reset_sequences"],
        ),
        (
            _item(
                marker=pytest.mark.django_db(
                    transaction=True, serialized_rollback=True
                ).mark
            ),
            ["serialized_rollback"],
        ),
        (
            _item(
                marker=pytest.mark.django_db(
                    transaction=True, available_apps=["tag"]
                ).mark
            ),
            ["available_apps"],
        ),
        (
            _item(
                marker=pytest.mark.django_db.mark,
                fixturenames=["django_db_reset_sequences"],
            ),
            ["django_db_reset_sequences"],
        ),
        (
            _item(
                cls=type(
                    "Serialized",
                    (TransactionTestCase,),
                    {"serialized_rollback": True},
                )
            ),
            ["serialized_rollback"],
        ),
        (_item(cls=TransactionTestCase), []),
        (_item(), []),
    ],
)
def test_the_options_the_restore_cannot_serve_are_named(item, expected):
    assert _seed_bypassing_options(item) == expected
