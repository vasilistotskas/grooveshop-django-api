"""``0080`` clears the declaration beside a number, ``0081`` constrains.

The harness of ``test_migration_description_not_null``. The rows to repair
are those a pod that did not know the flag wrote during ``0078``'s rollout: a
number on a product already declared to have none.
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase

from product.factories.product import ProductFactory
from product.models.product import Product
from tests.utils.migrations import migrate_to

BEFORE = ("product", "0079_unique_upload_names")
AFTER = ("product", "0081_product_no_identifiers_empty")
CONSTRAINT = "product_no_identifiers_empty"


def _constrained() -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT convalidated FROM pg_constraint WHERE conname = %s",
            [CONSTRAINT],
        )
        return cursor.fetchall() == [(True,)]


def _settle_deferred_constraints() -> None:
    """Rows written just before an ALTER leave pending FK trigger events,
    which PostgreSQL refuses to ALTER around inside one transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class TestNoIdentifiersBesideANumber(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.products = [
            ProductFactory(num_images=0, num_reviews=0) for _ in range(5)
        ]
        _settle_deferred_constraints()
        migrate_to(BEFORE)

    def test_the_number_stays_and_the_declaration_goes(self):
        gtin, mpn, deleted, declared, plain = (p.pk for p in self.products)
        rows = Product._base_manager.all()
        rows.filter(pk=gtin).update(
            has_no_identifiers=True, gtin="4006381333931"
        )
        rows.filter(pk=mpn).update(has_no_identifiers=True, mpn="X")
        rows.filter(pk=deleted).update(
            has_no_identifiers=True, mpn="Y", is_deleted=True
        )
        rows.filter(pk=declared).update(has_no_identifiers=True)
        rows.filter(pk=plain).update(mpn="Z")

        migrate_to(AFTER)

        assert {
            row["pk"]: (row["has_no_identifiers"], row["gtin"], row["mpn"])
            for row in rows.filter(pk__in=[p.pk for p in self.products]).values(
                "pk", "has_no_identifiers", "gtin", "mpn"
            )
        } == {
            gtin: (False, "4006381333931", ""),
            mpn: (False, "", "X"),
            deleted: (False, "", "Y"),
            declared: (True, "", ""),
            plain: (False, "", "Z"),
        }
        assert _constrained()

    def test_the_reverse_drops_the_constraint(self):
        migrate_to(AFTER)
        assert _constrained()

        migrate_to(BEFORE)

        assert not _constrained()
