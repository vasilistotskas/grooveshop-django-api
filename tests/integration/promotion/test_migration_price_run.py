"""``promotion`` ``0010``, ``0011`` and ``0012_price_run`` through the real
``MigrationExecutor``: the deploy itself starts the run that records every
price again."""

from __future__ import annotations

from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from product.factories import ProductFactory
from product.tasks import reevaluate_price_episodes
from tenant.models import DeferredDispatch
from tests.utils.migrations import migrate_to

RUNS = [
    ("0009_stacking_help_texts", "0010_price_run"),
    ("0010_price_run", "0011_price_run"),
    ("0011_price_run", "0012_price_run"),
]


class TestPriceRun(TestCase):
    def _queued(self, before: str, after: str) -> list[DeferredDispatch]:
        migrate_to(("promotion", before))
        DeferredDispatch.objects.all().delete()
        migrate_to(("promotion", after))
        return list(DeferredDispatch.objects.all())

    def test_a_store_with_products_gets_one_run_once_the_release_serves(self):
        ProductFactory(num_images=0, num_reviews=0)
        for before, after in RUNS:
            with self.subTest(after):
                began = timezone.now()

                [row] = self._queued(before, after)

                assert row.task_name == reevaluate_price_episodes.name
                assert (row.args, row.kwargs, row.options) == ([], {}, {})
                assert row.headers == {"_schema_name": connection.schema_name}
                assert row.schema_name == connection.schema_name
                due = row.next_attempt_at - timedelta(minutes=15)
                assert began <= due <= timezone.now()

    def test_a_store_with_no_products_gets_none(self):
        for before, after in RUNS:
            with self.subTest(after):
                assert self._queued(before, after) == []
