"""``0125_order_placed_settlement_backfill`` gives each existing order the
settlement its pay way has now.

Drives the real ``MigrationExecutor`` across the migration, with rows
written through the historical models (the harness of
``test_migration_withdrawal_period_backfill``). PostgreSQL DDL is
transactional, so the ``TestCase`` transaction undoes the schema changes.
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase

from tests.utils.migrations import migrate_to

BEFORE = ("order", "0124_order_placed_settlement")
AFTER = ("order", "0125_order_placed_settlement_backfill")


def _settle_deferred_constraints():
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class TestPlacedSettlementBackfill(TestCase):
    @classmethod
    def setUpTestData(cls):
        migrate_to(BEFORE)

    def test_each_order_gets_the_settlement_of_its_pay_way(self):
        apps = migrate_to(BEFORE)
        PayWay = apps.get_model("pay_way", "PayWay")
        Order = apps.get_model("order", "Order")
        expected = {}
        for settlement in (
            "online",
            "courier_cash",
            "carrier_terminal",
            "offline_transfer",
        ):
            pay_way = PayWay.objects.create(
                key=f"key_{settlement}", settlement=settlement
            )
            expected[Order.objects.create(pay_way=pay_way).pk] = settlement
        expected[Order.objects.create(pay_way=None).pk] = "online"
        _settle_deferred_constraints()

        Order = migrate_to(AFTER).get_model("order", "Order")

        self.assertEqual(
            dict(
                Order.objects.filter(pk__in=expected).values_list(
                    "pk", "placed_settlement"
                )
            ),
            expected,
        )
