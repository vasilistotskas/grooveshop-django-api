"""``0091_spells_off_sale`` and ``0094_spells_sold_out`` through the real
``MigrationExecutor``.

Rows are written with the historical models before each (every spell still
says "on sale"), the migration runs, and the result
is read back. ``TestCase`` rolls everything back with the transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from product.tasks import reevaluate_price_episodes, sync_price_records
from tests.utils.migrations import migrate_to

NOW = datetime.now(tz=UTC)

#: (days ago, history type, active, is_deleted), and the stock.
type State = tuple[float, str, bool, bool] | tuple[float, str, bool, bool, int]


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


class RunsTheMigration(TestCase):
    __test__ = False

    @classmethod
    def setUpTestData(cls):
        migrate_to(cls.BEFORE)

    BEFORE: tuple[str, str]
    AFTER: tuple[str, str]

    def _run(
        self,
        *,
        spells: list[tuple[str, float, float | None]],
        history: list[State],
        active: bool = True,
        stock: int = 5,
        off_sale: tuple[int, ...] = (),
        prior: str | None = None,
        started: float | None = None,
    ):
        """*spells* are ``(price, from, to)`` in days ago, those at the
        indexes *off_sale* marked so already."""
        before = migrate_to(self.BEFORE)
        Product = before.get_model("product", "Product")
        Historical = before.get_model("product", "HistoricalProduct")
        Spell = before.get_model("product", "ProductPriceSpell")
        Vat = before.get_model("vat", "Vat")
        vat_id = Vat.objects.get_or_create(value=Decimal("24.0"))[0].pk
        shared = {
            "uuid": uuid.uuid4(),
            "sku": str(uuid.uuid4()),
            "slug": str(uuid.uuid4()),
            "price": Decimal(10),
            "price_currency": "EUR",
            "vat_id": vat_id,
        }
        product = Product.objects.create(
            **shared,
            active=active,
            stock=stock,
            effective_price=Decimal(spells[-1][0]),
            prior_price=None if prior is None else Decimal(prior),
            reduction_started_at=None if started is None else ago(started),
        )
        for index, (price, start, end) in enumerate(spells):
            Spell.objects.create(
                product_id=product.pk,
                price=Decimal(price),
                price_currency="EUR",
                valid_from=ago(start),
                valid_to=None if end is None else ago(end),
                on_sale=index not in off_sale,
            )
        for at, history_type, row_active, is_deleted, *in_stock in history:
            Historical.objects.create(
                **shared,
                id=product.pk,
                active=row_active,
                is_deleted=is_deleted,
                stock=in_stock[0] if in_stock else 5,
                created_at=NOW,
                updated_at=NOW,
                history_date=ago(at),
                history_type=history_type,
            )
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        with CaptureQueriesContext(connection) as queries:
            after = migrate_to(self.AFTER)
        self.queries = [query["sql"] for query in queries]
        self.queued = list(
            after.get_model("tenant", "DeferredDispatch").objects.values(
                "task_name", "kwargs", "headers", "schema_name", "options"
            )
        )
        product = after.get_model("product", "Product").objects.get(
            pk=product.pk
        )
        record = [
            (
                f"{spell.price.amount:.2f}",
                spell.valid_from,
                spell.valid_to,
                spell.on_sale,
            )
            for spell in after.get_model("product", "ProductPriceSpell")
            .objects.filter(product_id=product.pk)
            .order_by("valid_from")
        ]
        return record, product


class TestOffSaleMigration(RunsTheMigration):
    __test__ = True

    BEFORE = ("product", "0090_price_spell_on_sale")
    AFTER = ("product", "0091_spells_off_sale")

    def test_a_reduction_from_a_price_nobody_was_offered_is_withdrawn(self):
        # On sale at 12.40; hidden 50 days ago, raised two days later; back
        # 10 days ago with a markdown, "from 24.80".
        record, product = self._run(
            spells=[
                ("12.40", 100, 48),
                ("24.80", 48, 10),
                ("9.92", 10, None),
            ],
            history=[
                (100, "+", True, False),
                (50, "~", False, False),
                (48, "~", False, False),
                (10, "~", True, False),
            ],
            prior="24.80",
            started=10,
        )

        assert record == [
            ("12.40", ago(100), ago(50), True),
            ("12.40", ago(50), ago(48), False),
            ("24.80", ago(48), ago(10), False),
            ("9.92", ago(10), None, True),
        ]
        assert product.prior_price is None
        assert product.reduction_started_at == ago(10)
        # Search and the storefront's pages follow once the release serves.
        assert self.queued == [
            {
                "task_name": sync_price_records.name,
                "kwargs": {"product_ids": [product.pk]},
                "headers": {"_schema_name": connection.schema_name},
                "schema_name": connection.schema_name,
                "options": {},
            }
        ]

    def test_the_products_are_locked_in_pk_order_first(self):
        self._run(spells=[("12.40", 100, None)], history=[])

        [lock] = [sql for sql in self.queries if "FOR NO KEY UPDATE" in sql]
        assert 'ORDER BY "product_product"."id" ASC' in lock
        first_spells = next(
            index
            for index, sql in enumerate(self.queries)
            if sql.startswith("SELECT") and "product_productpricespell" in sql
        )
        assert self.queries.index(lock) < first_spells

    def test_a_short_time_off_sale_leaves_the_last_price_seen(self):
        _record, product = self._run(
            spells=[("12.40", 100, 20), ("24.80", 20, 10), ("9.92", 10, None)],
            history=[
                (100, "+", True, False),
                (20, "~", False, False),
                (10, "~", True, False),
            ],
            prior="24.80",
            started=10,
        )

        assert product.prior_price == Decimal("12.40")
        assert product.reduction_started_at == ago(10)

    def test_a_deletion_is_time_off_sale_and_the_current_spell_is_cut(self):
        record, _product = self._run(
            spells=[("12.40", 100, None)],
            history=[
                (100, "+", True, False),
                (30, "~", True, True),
                (20, "~", True, False),
                (5, "~", False, False),
            ],
            active=False,
        )

        assert record == [
            ("12.40", ago(100), ago(30), True),
            ("12.40", ago(30), ago(20), False),
            ("12.40", ago(20), ago(5), True),
            ("12.40", ago(5), None, False),
        ]

    def test_a_product_made_off_sale_was_off_sale_from_the_start(self):
        # The history row is written a moment after the spell it belongs to.
        moment = timedelta(milliseconds=40) / timedelta(days=1)
        record, product = self._run(
            spells=[("12.40", 60, 10), ("9.92", 10, None)],
            history=[
                (60 - moment, "+", False, False),
                (10 - moment, "~", True, False),
            ],
            prior="12.40",
            started=10,
        )

        assert record == [
            ("12.40", ago(60), ago(10), False),
            ("9.92", ago(10), None, True),
        ]
        assert product.prior_price is None

    def test_a_product_hidden_before_its_oldest_row_was_never_offered(self):
        for history in ([], [(300, "~", False, False)]):
            with self.subTest(history=history):
                record, _product = self._run(
                    spells=[("12.40", 400, 200), ("24.80", 200, None)],
                    history=history,
                    active=False,
                )

                assert record == [
                    ("12.40", ago(400), ago(200), False),
                    ("24.80", ago(200), None, False),
                ]
                assert self.queued == []

    def test_a_product_always_on_sale_is_left_alone(self):
        # The oldest row left is no creation: nothing says it was off sale.
        spells = [("12.40", 100, 10), ("9.92", 10, None)]
        record, product = self._run(
            spells=spells,
            history=[(40, "~", True, False), (10, "~", True, False)],
            prior="12.40",
            started=10,
        )

        assert record == [
            ("12.40", ago(100), ago(10), True),
            ("9.92", ago(10), None, True),
        ]
        assert product.prior_price == Decimal("12.40")
        assert self.queued == []

    def test_a_change_that_left_no_history_is_dated_now(self):
        record, _product = self._run(
            spells=[("12.40", 100, None)],
            history=[(100, "+", True, False)],
            active=False,
        )

        [first, second] = record
        assert first[1] == ago(100)
        assert first[2] == second[1] >= NOW
        assert (first[3], second[2:]) == (True, (None, False))


class TestSoldOutMigration(RunsTheMigration):
    __test__ = True

    BEFORE = ("product", "0093_catalogue_undo")
    AFTER = ("product", "0094_spells_sold_out")

    def test_a_reduction_from_a_price_nobody_could_buy_at_is_withdrawn(self):
        # In stock at 12.40; sold out 50 days ago, raised two days later;
        # back 10 days ago with a markdown, "from 24.80".
        record, product = self._run(
            spells=[("12.40", 100, 48), ("24.80", 48, 10), ("9.92", 10, None)],
            history=[
                (100, "+", True, False, 9),
                (70, "~", True, False, 2),
                (50, "~", True, False, 0),
                (48, "~", True, False, 0),
                (10, "~", True, False, 5),
                (3, "~", True, False, 4),
            ],
            prior="24.80",
            started=10,
        )

        assert record == [
            ("12.40", ago(100), ago(50), True),
            ("12.40", ago(50), ago(48), False),
            ("24.80", ago(48), ago(10), False),
            ("9.92", ago(10), None, True),
        ]
        assert product.prior_price is None
        assert product.reduction_started_at == ago(10)
        store = {
            "headers": {"_schema_name": connection.schema_name},
            "schema_name": connection.schema_name,
            "options": {},
        }
        # The pages of the corrected one, and what the release still serving
        # sells out until the new one does.
        assert self.queued == [
            {
                "task_name": sync_price_records.name,
                "kwargs": {"product_ids": [product.pk]},
                **store,
            },
            {
                "task_name": reevaluate_price_episodes.name,
                "kwargs": {},
                **store,
            },
        ]

    def test_sold_out_now_keeps_the_reduction_it_was_offered_at(self):
        record, product = self._run(
            spells=[("12.40", 100, 10), ("9.92", 10, None)],
            history=[
                (100, "+", True, False, 9),
                (10, "~", True, False, 1),
                (5, "~", True, False, 0),
            ],
            stock=0,
            prior="12.40",
            started=10,
        )

        assert record == [
            ("12.40", ago(100), ago(10), True),
            ("9.92", ago(10), ago(5), True),
            ("9.92", ago(5), None, False),
        ]
        assert product.prior_price == Decimal("12.40")

    def test_time_off_sale_older_than_the_history_stays_marked(self):
        # Hidden more than a year ago: no history row is left to say so.
        spells = [
            ("12.40", 500, 450),
            ("24.80", 450, 400),
            ("12.40", 400, None),
        ]
        record, _product = self._run(
            spells=spells,
            off_sale=(1,),
            history=[
                (300, "~", True, False, 4),
                (20, "~", True, False, 0),
                (10, "~", True, False, 4),
            ],
        )

        assert record == [
            ("12.40", ago(500), ago(450), True),
            ("24.80", ago(450), ago(400), False),
            ("12.40", ago(400), ago(20), True),
            ("12.40", ago(20), ago(10), False),
            ("12.40", ago(10), None, True),
        ]

    def test_a_product_never_sold_out_is_left_alone(self):
        record, product = self._run(
            spells=[("12.40", 100, 10), ("9.92", 10, None)],
            history=[
                (100, "+", True, False, 9),
                (10, "~", True, False, 1),
            ],
            prior="12.40",
            started=10,
        )

        assert record == [
            ("12.40", ago(100), ago(10), True),
            ("9.92", ago(10), None, True),
        ]
        assert product.prior_price == Decimal("12.40")
        assert [row["task_name"] for row in self.queued] == [
            reevaluate_price_episodes.name
        ]
