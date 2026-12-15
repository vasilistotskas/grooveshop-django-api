"""``0129_withdrawal_refunded_by_backfill`` records each statement already
refunded as staff's word, so a failed refund never reopens it.

Drives the real ``MigrationExecutor`` across the migration, with rows
written through the historical models (the harness of
``test_migration_withdrawal_period_backfill``).
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase

from tests.utils.migrations import migrate_to

BEFORE = ("order", "0128_withdrawal_refunded_by")
AFTER = ("order", "0129_withdrawal_refunded_by_backfill")


class TestWithdrawalRefundedByBackfill(TestCase):
    @classmethod
    def setUpTestData(cls):
        migrate_to(BEFORE)

    def test_a_refunded_statement_is_recorded_as_staff_word(self):
        apps = migrate_to(BEFORE)
        order = apps.get_model("order", "Order").objects.create()
        OrderWithdrawal = apps.get_model("order", "OrderWithdrawal")
        pks = {
            status: OrderWithdrawal.objects.create(
                order=order,
                full_name="Maria Papadopoulou",
                email="maria@example.com",
                status=status,
            ).pk
            for status in ("submitted", "accepted", "rejected", "refunded")
        }
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        OrderWithdrawal = migrate_to(AFTER).get_model(
            "order", "OrderWithdrawal"
        )
        refunded_by = dict(
            OrderWithdrawal.objects.filter(pk__in=pks.values()).values_list(
                "status", "refunded_by"
            )
        )
        self.assertEqual(
            refunded_by,
            {
                "submitted": "",
                "accepted": "",
                "rejected": "",
                "refunded": "staff",
            },
        )
