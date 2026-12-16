"""``0133_refund_line_claims_backfill`` gives each refund by lines already made
what it claimed for its lines: the sum of its rows for the line, over all its
shares.

Drives the real ``MigrationExecutor`` across the migration, with rows written
through the historical models. PostgreSQL DDL is transactional, so the
``TestCase`` transaction undoes the schema changes.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from django.db import connection
from django.test import TestCase

from tests.utils.migrations import migrate_to

BEFORE = ("order", "0132_refund_line_claims")
AFTER = ("order", "0133_refund_line_claims_backfill")


class TestRefundLineClaimsBackfill(TestCase):
    @classmethod
    def setUpTestData(cls):
        migrate_to(BEFORE)

    def test_every_row_of_a_refund_gets_what_it_claimed_of_the_line(self):
        apps = migrate_to(BEFORE)
        order = apps.get_model("order", "Order").objects.create()
        OrderItem = apps.get_model("order", "OrderItem")
        vat = apps.get_model("vat", "Vat").objects.get_or_create(value=24)[0]
        product = apps.get_model("product", "Product").objects.create(
            price=10, sku=uuid4().hex, vat=vat
        )
        first, second = [
            OrderItem.objects.create(
                order=order, product=product, price=10, quantity=3
            )
            for _ in range(2)
        ]
        Attempt = apps.get_model("order", "RefundAttempt")
        Allocation = apps.get_model("order", "CreditAllocation")

        def share(request_id, status="SETTLED"):
            return Attempt.objects.create(
                order=order,
                amount=20,
                request_id=request_id,
                status=status,
            )

        def row(attempt, amount, *, item=None, kind="goods", points=0):
            return Allocation.objects.create(
                order=order,
                refund_attempt=attempt,
                item=item,
                kind=kind,
                rate=Decimal("24.00"),
                quantity=2 if item else 0,
                amount=Decimal(amount),
                points=Decimal(points),
            ).pk

        request, other = uuid4(), uuid4()
        paid, declined = share(request), share(request, "DECLINED")
        expected = {
            row(paid, "15.00", item=first): Decimal("20.00"),
            row(declined, "4.00", item=first, points="1.00"): Decimal("20.00"),
            row(declined, "10.00", item=second): Decimal("10.00"),
            row(declined, "3.00", kind="shipping"): Decimal(0),
            row(share(other), "10.00", item=first): Decimal("10.00"),
            row(share(None), "7.00", kind=""): Decimal(0),
        }
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        Allocation = migrate_to(AFTER).get_model("order", "CreditAllocation")

        self.assertEqual(
            dict(
                Allocation.objects.filter(pk__in=expected).values_list(
                    "pk", "line_claimed"
                )
            ),
            expected,
        )
