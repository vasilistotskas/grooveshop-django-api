"""``0122_order_withdrawal_period_backfill`` gives each existing order the
withdrawal period its store promised: ``max(14, RETURN_WINDOW_DAYS)``.

Drives the real ``MigrationExecutor`` across the migration, with rows
written through the historical models (the harness of
``test_migration_amount_due``). PostgreSQL DDL is transactional, so the
``TestCase`` transaction undoes the schema changes.
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase

from tests.utils.migrations import migrate_to

BEFORE = ("order", "0121_order_withdrawal_period_days")
AFTER = ("order", "0122_order_withdrawal_period_backfill")


def _settle_deferred_constraints():
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class TestWithdrawalPeriodBackfill(TestCase):
    @classmethod
    def setUpTestData(cls):
        migrate_to(BEFORE)

    def _orders_then_migrate(self, window: int | None, count: int = 2):
        apps = migrate_to(BEFORE)
        if window is not None:
            apps.get_model(
                "extra_settings", "Setting"
            ).objects.update_or_create(
                name="RETURN_WINDOW_DAYS",
                defaults={"value_type": "int", "value_int": window},
            )
        Order = apps.get_model("order", "Order")
        pks = [Order.objects.create().pk for _ in range(count)]
        _settle_deferred_constraints()

        Order = migrate_to(AFTER).get_model("order", "Order")
        return list(
            Order.objects.filter(pk__in=pks).values_list(
                "withdrawal_period_days", flat=True
            )
        )

    def test_a_store_that_lengthened_its_window_gives_it_to_every_order(self):
        self.assertEqual(self._orders_then_migrate(30), [30, 30])

    def test_a_window_the_law_already_covers_leaves_the_floor(self):
        for window in (14, 7, 0):
            with self.subTest(window=window):
                self.assertEqual(self._orders_then_migrate(window), [14, 14])

    def test_a_store_without_the_setting_row_leaves_the_floor(self):
        apps = migrate_to(BEFORE)
        apps.get_model("extra_settings", "Setting").objects.filter(
            name="RETURN_WINDOW_DAYS"
        ).delete()

        self.assertEqual(self._orders_then_migrate(None), [14, 14])
