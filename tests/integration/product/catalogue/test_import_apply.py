"""Applying an import: what is written, and what is left alone (cases C)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest import mock

import psycopg
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from djmoney.money import Money

from meili.batching import _collector, collect_reindex
from order.inventory.stock import StockManager
from order.models.stock_log import StockLog
from product.catalogue import imports
from product.catalogue.imports import NotNow
from product.enum.catalogue import CatalogueJobError, CatalogueJobStatus
from product.factories.product import ProductFactory
from product.models import (
    CatalogueImport,
    CatalogueImportRow,
    CatalogueJob,
    Product,
    ProductPriceSpell,
    ProductTranslation,
)
from product.signals import product_back_in_stock
from product.tasks import (
    apply_catalogue_import,
    check_catalogue_import,
    cleanup_catalogue_files,
    resume_catalogue_imports,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    problems,
    rows_of,
    uploaded,
)
from tests.utils.concurrency import in_thread, lock_held_elsewhere
from tests.utils.staff import bind_store_tenant
from vat.models import Vat

#: As long as another session's part of a race may take.
SECONDS = 10
STORE = {"_schema_name": "catalogue_store"}
HEAD = ["sku", "price", "discount_percent", "stock", "name_el", "mpn"]


def product(sku: str, **fields) -> Product:
    return ProductFactory(
        sku=sku,
        **{
            "price": Money(Decimal("10.00"), "EUR"),
            "discount_percent": Decimal(0),
            "stock": 8,
            "mpn": "",
            "num_images": 0,
            **fields,
        },
    )


@pytest.fixture
def mug() -> Product:
    return product("mug")


def line(sku: str, **cells) -> list:
    return [cells.get(key, "") if key != "sku" else sku for key in HEAD]


def file_of(*lines: list) -> bytes:
    return csv_file(HEAD, *lines)


def everything() -> list:
    """Every row an import could write, of every product."""
    return [
        list(model.objects.order_by("pk").values())
        for model in (
            Product,
            ProductTranslation,
            Product.history.model,
            StockLog,
            ProductPriceSpell,
        )
    ]


def states(this: CatalogueImport) -> list[str]:
    return [row.state for row in rows_of(this)]


def test_nothing_is_written_before_a_person_applies_it(owner, mug):
    before = everything()

    this = uploaded(
        owner,
        file_of(
            line("mug", price=5, stock=0, name_el="Άλλο", discount_percent=10)
        ),
    )

    assert this.job.status == CatalogueJobStatus.REVIEW
    assert this.to_update == 1
    assert everything() == before


def test_our_own_file_applied_would_write_nothing(owner, mug):
    this = uploaded(owner, file_of(line("mug", price=10, stock=8)))

    with pytest.raises(NotNow, match="The file changes nothing"):
        apply_all(this, owner)


def test_one_field_writes_one_history_row_that_says_who_and_why(owner, mug):
    before = mug.history.count()
    this = apply_all(
        uploaded(owner, file_of(line("mug", mpn="M-2"), line("mug2"))),
        owner,
        skip_errors=True,
    )

    mug.refresh_from_db()
    newest = mug.history.first()
    assert this.job.status == CatalogueJobStatus.DONE
    assert (this.applied, this.partly, this.failed) == (1, 0, 0)
    assert mug.mpn == "M-2"
    assert mug.history.count() == before + 1
    assert newest.history_change_reason == f"catalogue import #{this.job_id}"
    assert newest.history_user_id == owner.pk
    assert StockLog.objects.count() == 0


def test_a_text_is_saved_and_the_product_says_it_changed(owner, mug):
    before, updated = mug.history.count(), mug.updated_at

    apply_all(uploaded(owner, file_of(line("mug", name_el="Ποτήρι"))), owner)

    mug = Product.objects.get(pk=mug.pk)
    names = dict(mug.translations.values_list("language_code", "name"))
    assert names["el"] == "Ποτήρι"
    assert mug.history.count() == before + 1
    assert mug.updated_at > updated


def test_a_stock_writes_one_log_row(owner, mug):
    before = mug.history.count()

    apply_all(uploaded(owner, file_of(line("mug", stock=3, mpn="M"))), owner)

    [log] = StockLog.objects.all()
    mug.refresh_from_db()
    assert mug.stock == 3
    assert (log.stock_before, log.stock_after, log.reason_code) == (
        8,
        3,
        "catalogue_import",
    )
    assert log.performed_by_staff_id == owner.pk
    assert set(mug.history.values_list("history_user_id", flat=True)[:2]) == {
        owner.pk
    }
    # The field and the stock are two saves of the product.
    assert list(mug.history.values_list("stock", flat=True)[:2]) == [3, 8]
    assert mug.history.count() == before + 2


def test_a_stock_alone_says_who_in_the_history(owner, mug):
    Product.objects.filter(pk=mug.pk).update(changed_by_id=None)

    apply_all(uploaded(owner, file_of(line("mug", stock=3))), owner)

    newest = mug.history.first()
    assert (newest.stock, newest.history_user_id) == (3, owner.pk)


def test_a_price_leaves_the_records_an_edit_by_hand_leaves(owner):
    def records(sku: str) -> list:
        found = Product.objects.get(sku=sku)
        return [
            found.effective_price,
            found.prior_price,
            found.reduction_started_at is not None,
            [
                (spell.price.amount, spell.valid_to is None)
                for spell in ProductPriceSpell.objects.filter(
                    product=found
                ).order_by("pk")
            ],
        ]

    vat = product("by-hand").vat
    product("by-file", vat=vat)
    ProductPriceSpell.objects.update(
        valid_from=timezone.now() - timedelta(days=60)
    )
    by_hand = Product.objects.get(sku="by-hand")
    by_hand.price, by_hand.discount_percent = (
        Money(Decimal("9.00"), "EUR"),
        Decimal(10),
    )
    by_hand.save()

    apply_all(
        uploaded(owner, file_of(line("by-file", price=9, discount_percent=10))),
        owner,
    )

    assert records("by-file") == records("by-hand")
    assert records("by-file")[1] is not None


class TestBackOnSale:
    """What shoppers are told, by the table in ``docs/product-pricing.md``:
    against what they saw last, however many saves an import takes."""

    @pytest.fixture
    def told(self):
        told: list[int] = []

        def tell(sender, instance, **kwargs) -> None:
            told.append(instance.stock)

        product_back_in_stock.connect(tell, weak=False)
        yield told
        product_back_in_stock.disconnect(tell)

    @pytest.mark.parametrize(("last_seen", "stocks"), [(0, [4]), (3, [])])
    def test_with_a_new_stock(self, owner, mug, told, last_seen, stocks):
        Product.objects.filter(pk=mug.pk).update(active=True, stock=last_seen)
        mug.refresh_from_db()
        mug.active = False
        mug.save()
        Product.objects.filter(pk=mug.pk).update(stock=0)

        apply_all(
            uploaded(
                owner, csv_file(["sku", "active", "stock"], ["mug", 1, 4])
            ),
            owner,
        )

        mug.refresh_from_db()
        assert (mug.active, mug.stock, told) == (True, 4, stocks)
        assert list(mug.history.values_list("stock", flat=True)[:2]) == [4, 4]
        logs = StockLog.objects.filter(reason_code="catalogue_import")
        assert logs.count() == 1


class TestChangedMeanwhile:
    def test_a_field_someone_edited_is_left_and_the_rest_is_written(
        self, owner, mug
    ):
        this = uploaded(owner, file_of(line("mug", name_el="Α", mpn="file")))
        mug.mpn = "by hand"
        mug.save()

        this = apply_all(this, owner)

        mug = Product.objects.get(pk=mug.pk)
        [row] = rows_of(this)
        assert (row.state, this.partly) == ("PARTLY", 1)
        assert problems(row) == [("mpn", "warning")]
        assert mug.mpn == "by hand"
        assert mug.translations.get(language_code="el").name == "Α"

    def test_a_sale_keeps_its_stock(self, owner, mug):
        this = uploaded(owner, file_of(line("mug", stock=20)))
        StockManager.set_stock(mug.pk, 7, reason_code="manual_adjustment")

        this = apply_all(this, owner)

        mug.refresh_from_db()
        assert (mug.stock, states(this)) == (7, ["PARTLY"])

    def test_a_discount_does_not_go_on_a_price_it_was_not_shown_with(
        self, owner, mug
    ):
        this = uploaded(
            owner, file_of(line("mug", price=9, discount_percent=50, mpn="M"))
        )
        mug.price = Money(Decimal("5.00"), "EUR")
        mug.save()

        apply_all(this, owner)

        mug.refresh_from_db()
        assert (mug.price.amount, mug.discount_percent, mug.mpn) == (5, 0, "M")

    @pytest.mark.parametrize(
        ("cells", "field", "by_hand"),
        [
            ({"discount_percent": 20}, "price", 30),
            ({"discount_percent": 20}, "vat", 13),
            ({"price": 9}, "discount_percent", 50),
            ({"price": 9}, "vat", 13),
            ({"vat": 13}, "price", 30),
            ({"vat": 13}, "discount_percent", 50),
        ],
    )
    def test_a_price_is_approved_with_its_discount_and_its_vat(
        self, owner, cells, field, by_hand
    ):
        """Also with those of the three the file does not change."""
        rates = {
            rate: Vat.objects.get_or_create(value=Decimal(rate))[0]
            for rate in (13, 24)
        }
        mug = product("mug", vat=rates[24])
        content = csv_file(
            ["sku", *cells, "mpn"], ["mug", *cells.values(), "M"]
        )
        this = uploaded(owner, content)
        setattr(mug, field, rates[by_hand] if field == "vat" else by_hand)
        mug.save()

        this = apply_all(this, owner)

        mug = Product.objects.get(pk=mug.pk)
        [row] = rows_of(this)
        assert {
            "price": mug.price.amount,
            "discount_percent": mug.discount_percent,
            "vat": mug.vat.value,
        } == {"price": 10, "discount_percent": 0, "vat": 24, field: by_hand}
        assert (row.state, row.left, row.wrote) == ("PARTLY", [*cells], ["mpn"])

    def test_a_discount_alone_goes_on_the_price_it_was_shown_with(
        self, owner, mug
    ):
        this = uploaded(owner, file_of(line("mug", discount_percent=20)))

        this = apply_all(this, owner)

        mug.refresh_from_db()
        assert (mug.discount_percent, states(this)) == (20, ["APPLIED"])

    def test_the_same_edit_by_hand_is_no_conflict(self, owner, mug):
        this = uploaded(owner, file_of(line("mug", mpn="M")))
        mug.mpn = "M"
        mug.save()
        before = mug.history.count()

        this = apply_all(this, owner)

        assert states(this) == ["APPLIED"]
        assert mug.history.count() == before

    def test_the_second_of_two_previews(self, owner, mug):
        first = uploaded(owner, file_of(line("mug", price=5)))
        second = uploaded(owner, file_of(line("mug", price=6)))

        apply_all(first, owner)
        second = apply_all(second, owner)

        mug.refresh_from_db()
        assert (mug.price.amount, states(second)) == (5, ["PARTLY"])


class TestARowThatFails:
    @pytest.fixture
    def three(self, owner) -> CatalogueImport:
        for sku in "abc":
            product(sku)
        return uploaded(
            owner, file_of(*(line(sku, mpn="M", stock=1) for sku in "abc"))
        )

    def left(self) -> list[tuple]:
        return list(
            Product.objects.order_by("sku").values_list("sku", "mpn", "stock")
        )

    def test_a_product_deleted_meanwhile(self, owner, three):
        Product.objects.get(sku="b").delete()

        three = apply_all(three, owner)

        assert states(three) == ["APPLIED", "FAILED", "APPLIED"]
        assert self.left() == [("a", "M", 1), ("b", "", 8), ("c", "M", 1)]
        assert Product.objects.get(sku="b").is_deleted

    def test_a_row_is_written_whole_or_not_at_all(self, owner, three):
        real = StockManager.set_stock

        def refuse_b(product_id, *args, **kwargs):
            if Product.objects.get(pk=product_id).sku == "b":
                raise ValidationError("no")
            return real(product_id, *args, **kwargs)

        with mock.patch.object(StockManager, "set_stock", refuse_b):
            three = apply_all(three, owner)

        assert states(three) == ["APPLIED", "FAILED", "APPLIED"]
        assert self.left() == [("a", "M", 1), ("b", "", 8), ("c", "M", 1)]

    def test_a_bug_with_one_product_fails_that_row(self, owner, three):
        real = imports.save_changes

        def broken(product_id, *args, **kwargs):
            if Product.objects.get(pk=product_id).sku == "b":
                raise IndexError
            return real(product_id, *args, **kwargs)

        with mock.patch.object(imports, "save_changes", broken):
            three = apply_all(three, owner)

        assert states(three) == ["APPLIED", "FAILED", "APPLIED"]
        assert rows_of(three)[1].problems[-1]["text"] == (
            "Something went wrong with this product."
        )

    @pytest.mark.parametrize(
        "error", [SoftTimeLimitExceeded, OperationalError, ConnectionError]
    )
    def test_what_is_not_about_the_row_is_not_its_failure(
        self, owner, three, error
    ):
        with (
            mock.patch.object(imports, "save_changes", side_effect=error),
            pytest.raises(error),
        ):
            apply_all(three, owner)

        assert states(three) == ["WAITING"] * 3


@pytest.mark.django_db(transaction=True)
def test_a_product_that_stays_locked(owner, monkeypatch):
    monkeypatch.setattr(imports, "LOCK_WAIT_MS", 200)
    for sku in "abc":
        product(sku)
    this = uploaded(owner, file_of(*(line(sku, mpn="M") for sku in "abc")))
    held = Product.objects.get(sku="b")

    with psycopg.connect(**connection.get_connection_params()) as other:
        other.execute(
            "SELECT 1 FROM product_product WHERE id = %s FOR UPDATE", [held.pk]
        )
        this = apply_all(this, owner)
        other.rollback()

    assert states(this) == ["APPLIED", "FAILED", "APPLIED"]
    assert (this.applied, this.failed) == (2, 1)
    assert rows_of(this)[1].problems[-1]["text"] == (
        "Something else was changing the product."
    )


class TestWhoMayStart:
    def test_errors_need_the_word_to_skip_them(self, owner, mug):
        this = uploaded(owner, file_of(line("mug", mpn="M"), line("nope")))

        with pytest.raises(NotNow, match="Some rows have errors"):
            imports.start_applying(
                this.job_id, owner, skip_errors=False, may_set_cost=True
            )

        assert apply_all(this, owner, skip_errors=True).applied == 1

    def test_one_that_was_applied_is_not_applied_again(self, owner, mug):
        this = apply_all(uploaded(owner, file_of(line("mug", mpn="M"))), owner)

        with pytest.raises(NotNow, match="is not waiting to be applied"):
            apply_all(this, owner)

    def test_one_that_is_still_read(self, owner, mug):
        job = imports.request_import(
            owner,
            ContentFile(file_of(line("mug", mpn="M")), name="x"),
            may_set_cost=False,
            language="en",
        )

        with pytest.raises(NotNow, match="is not waiting to be applied"):
            imports.start_applying(
                job.pk, owner, skip_errors=True, may_set_cost=True
            )

    def test_cost_prices_are_applied_by_who_may_see_them(self, owner, mug):
        this = uploaded(
            owner,
            csv_file(["sku", "cost_price"], ["mug", 3]),
            may_set_cost=True,
        )

        with pytest.raises(NotNow, match="only an owner can apply"):
            imports.start_applying(
                this.job_id, owner, skip_errors=False, may_set_cost=False
            )

        apply_all(this, owner)
        mug.refresh_from_db()
        assert mug.cost_price.amount == 3


class TestOneAtATime:
    def upload(self, owner, content: bytes) -> CatalogueJob:
        return imports.request_import(
            owner,
            ContentFile(content, name="x"),
            may_set_cost=False,
            language="en",
        )

    def test_a_second_upload_waits_for_the_first(
        self, owner, mug, private_root
    ):
        first = self.upload(owner, file_of(line("mug", mpn="M")))
        files = sorted(private_root.rglob("*.csv"))

        with pytest.raises(NotNow, match="Another import"):
            self.upload(owner, file_of(line("mug", mpn="N")))

        assert CatalogueJob.objects.count() == 1
        assert sorted(private_root.rglob("*.csv")) == files
        imports.check(first.pk)
        self.upload(owner, file_of(line("mug", mpn="N")))

    def test_a_second_apply_waits_for_the_first(self, owner, mug):
        first = uploaded(owner, file_of(line("mug", mpn="M")))
        second = uploaded(owner, file_of(line("mug", mpn="N")))
        imports.start_applying(
            first.job_id, owner, skip_errors=False, may_set_cost=False
        )

        with pytest.raises(NotNow, match="Another import"):
            imports.start_applying(
                second.job_id, owner, skip_errors=False, may_set_cost=False
            )

        second.job.refresh_from_db()
        assert second.job.status == CatalogueJobStatus.REVIEW


class TestInterrupted:
    """A worker that dies, a message twice, a deploy in the middle."""

    @pytest.fixture
    def started(self, owner, monkeypatch) -> CatalogueImport:
        monkeypatch.setattr(imports, "APPLY_CHUNK", 2)
        for number in range(5):
            product(f"p{number}")
        this = uploaded(
            owner, file_of(*(line(f"p{n}", stock=1) for n in range(5)))
        )
        imports.start_applying(
            this.job_id, owner, skip_errors=False, may_set_cost=False
        )
        return this

    def test_killed_inside_a_chunk_it_goes_on_at_the_next_row(self, started):
        real = imports.save_changes
        calls = []

        def die_on_the_second(product_id, *args, **kwargs):
            calls.append(product_id)
            if len(calls) == 2:
                raise SystemExit
            return real(product_id, *args, **kwargs)

        with (
            mock.patch.object(imports, "save_changes", die_on_the_second),
            pytest.raises(SystemExit),
        ):
            imports.apply_chunk(started.job_id)
        assert states(started) == ["APPLIED", *["WAITING"] * 4]

        while imports.apply_chunk(started.job_id):
            pass

        assert states(started) == ["APPLIED"] * 5
        assert StockLog.objects.count() == 5

    def test_a_chunk_delivered_twice_writes_once(self, started):
        ids = list(started.rows.waiting().values_list("pk", flat=True)[:2])
        imports.apply_chunk(started.job_id)

        for row_id in ids:
            imports._apply_row(started, row_id)

        assert StockLog.objects.count() == 2

    @pytest.fixture
    def indexed(self, settings):
        """The products whose documents are queued for the search."""
        settings.MEILISEARCH = {**settings.MEILISEARCH, "OFFLINE": False}
        with mock.patch("meili.batching.dispatch_on_commit") as queue:

            def skus() -> list[str]:
                pks = {
                    pk
                    for call in queue.call_args_list
                    for pk in call.kwargs["kwargs"]["pks"]
                }
                queue.reset_mock()
                return sorted(
                    Product.objects.filter(translations__pk__in=pks)
                    .distinct()
                    .values_list("sku", flat=True)
                )

            yield skus

    @staticmethod
    def killed_after_the_first(this: CatalogueImport) -> None:
        """One row applied by a worker that never queued its documents."""
        [first] = this.rows.waiting().values_list("pk", flat=True)[:1]
        with collect_reindex():
            assert imports._apply_row(this, first) is True
            _collector.get().clear()

    def test_what_a_killed_worker_applied_is_indexed(self, started, indexed):
        self.killed_after_the_first(started)
        assert indexed() == []

        imports.apply_chunk(started.job_id)
        assert indexed() == ["p0", "p1", "p2"]

        imports.apply_chunk(started.job_id)
        assert indexed() == ["p3", "p4"]

    def test_out_of_time_it_goes_on_where_it_was(
        self, started, django_capture_on_commit_callbacks
    ):
        real, calls = imports.save_changes, []

        def out_of_time_on_the_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise SoftTimeLimitExceeded
            return real(*args, **kwargs)

        with (
            mock.patch.object(
                imports, "save_changes", out_of_time_on_the_second
            ),
            pytest.raises(SoftTimeLimitExceeded),
        ):
            apply_catalogue_import.apply(
                args=[started.job_id], headers=STORE, throw=True
            )

        started.refresh_from_db()
        started.job.refresh_from_db()
        assert started.job.status == CatalogueJobStatus.APPLYING
        assert started.is_busy is True
        assert states(started) == ["APPLIED", *["WAITING"] * 4]
        self.age(started.job_id)
        with django_capture_on_commit_callbacks(execute=True):
            resume_catalogue_imports.apply(headers=STORE).get()
        started.job.refresh_from_db()
        assert started.job.status == CatalogueJobStatus.DONE
        assert states(started) == ["APPLIED"] * 5

    def test_a_chunk_that_is_always_cut_moves_all_the_same(self, started):
        """Only an import that gets nowhere is given up on."""
        CatalogueImport.objects.filter(pk=started.pk).update(
            resumed=imports.MAX_RESUMES
        )
        self.killed_after_the_first(started)

        with (
            mock.patch.object(
                imports, "save_changes", side_effect=SoftTimeLimitExceeded
            ),
            pytest.raises(SoftTimeLimitExceeded),
        ):
            imports.apply_chunk(started.job_id)

        started.refresh_from_db()
        started.job.refresh_from_db()
        assert (started.resumed, started.applied, started.job.done) == (0, 1, 1)

    @pytest.mark.parametrize(
        "ended",
        [
            imports.stop,
            lambda job_id: imports.end(job_id, CatalogueJobError.TIMED_OUT),
        ],
    )
    def test_also_when_the_import_ends_there(self, started, indexed, ended):
        self.killed_after_the_first(started)

        ended(started.job_id)

        assert indexed() == ["p0"]
        started.refresh_from_db()
        assert started.applied == 1

    def test_stopped_inside_a_chunk(self, started):
        real, calls = imports.save_changes, []

        def stopped_at_the_first(product_id, *args, **kwargs):
            calls.append(product_id)
            left = real(product_id, *args, **kwargs)
            CatalogueJob.objects.filter(pk=started.job_id).update(
                status=CatalogueJobStatus.STOPPED
            )
            return left

        with mock.patch.object(imports, "save_changes", stopped_at_the_first):
            assert imports.apply_chunk(started.job_id) is False

        assert len(calls) == 1
        assert states(started) == ["APPLIED"] + ["WAITING"] * 4

    def test_stopped_between_two_chunks(self, started):
        assert imports.apply_chunk(started.job_id) is True

        imports.stop(started.job_id)

        assert imports.apply_chunk(started.job_id) is False
        started.refresh_from_db()
        started.job.refresh_from_db()
        assert started.job.status == CatalogueJobStatus.STOPPED
        assert (started.is_busy, started.applied) == (False, 2)
        assert states(started) == ["APPLIED"] * 2 + ["WAITING"] * 3
        with pytest.raises(NotNow, match="is not being applied"):
            imports.stop(started.job_id)

    def test_the_task_queues_the_next_chunk_until_there_is_none(
        self, started, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            apply_catalogue_import.apply(
                args=[started.job_id], headers=STORE
            ).get()

        started.job.refresh_from_db()
        assert started.job.status == CatalogueJobStatus.DONE
        assert states(started) == ["APPLIED"] * 5

    def test_a_lost_task_is_queued_again(self, started):
        def queued() -> list:
            with mock.patch("product.tasks.dispatch_on_commit") as dispatch:
                resume_catalogue_imports.apply(headers=STORE).get()
            return [call.args for call in dispatch.call_args_list]

        assert queued() == []
        self.age(started.job_id)

        assert queued() == [(apply_catalogue_import, [started.job_id])]
        # It counts as moved: the next sweep leaves it alone.
        assert queued() == []

    @staticmethod
    def age(job_id: int) -> None:
        CatalogueJob.objects.filter(pk=job_id).update(
            updated_at=timezone.now()
            - imports.STALLED_AFTER
            - timedelta(seconds=1)
        )

    def test_one_that_never_moves_is_ended(self, started):
        for _ in range(imports.MAX_RESUMES):
            self.age(started.job_id)
            assert len(imports.stalled()) == 1
        self.age(started.job_id)

        assert imports.stalled() == []
        started.refresh_from_db()
        started.job.refresh_from_db()
        assert started.is_busy is False
        assert started.job.error_code == CatalogueJobError.TIMED_OUT

    def test_a_chunk_that_moves_starts_the_count_again(self, started):
        self.age(started.job_id)
        imports.stalled()

        imports.apply_chunk(started.job_id)

        started.refresh_from_db()
        assert started.resumed == 0

    def test_a_check_that_was_cut_starts_over(self, owner, mug, monkeypatch):
        monkeypatch.setattr(imports, "CHECK_CHUNK", 1)
        started_job = imports.request_import(
            owner,
            ContentFile(file_of(line("mug", mpn="M"), line("nope")), name="x"),
            may_set_cost=False,
            language="en",
        )
        real, calls = imports._write_rows, []

        def die_on_the_second(*args):
            calls.append(1)
            if len(calls) == 2:
                raise SystemExit
            real(*args)

        with (
            mock.patch.object(imports, "_write_rows", die_on_the_second),
            pytest.raises(SystemExit),
        ):
            imports.check(started_job.pk)
        assert CatalogueImportRow.objects.count() == 1

        assert imports.check(started_job.pk) is True

        this = CatalogueImport.objects.get(job=started_job)
        assert [row.number for row in rows_of(this)] == [2, 3]
        assert imports.check(started_job.pk) is False


def test_an_unexpected_error_in_the_check_ends_the_import(owner, mug):
    job = imports.request_import(
        owner,
        ContentFile(file_of(line("mug", mpn="M")), name="x"),
        may_set_cost=False,
        language="en",
    )

    with (
        mock.patch.object(imports, "_read", side_effect=RuntimeError("bug")),
        pytest.raises(RuntimeError, match="bug"),
    ):
        check_catalogue_import.apply(args=[job.pk], headers=STORE, throw=True)

    job.refresh_from_db()
    assert (job.status, job.error_code) == ("FAILED", "UNEXPECTED")
    assert CatalogueImport.objects.get(job=job).is_busy is False


@pytest.mark.django_db(transaction=True)
def test_who_stops_an_import_waits_for_the_row_being_written(
    owner, monkeypatch
):
    for sku in "ab":
        product(sku)
    this = uploaded(owner, file_of(*(line(sku, mpn="M") for sku in "ab")))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    real, failures, stopping = imports.save_changes, [], []

    def stopped_meanwhile(*args, **kwargs):
        stopping.append(in_thread(lambda: imports.stop(this.job_id), failures))
        assert stopping[0].blocked_within(SECONDS)
        return real(*args, **kwargs)

    monkeypatch.setattr(imports, "save_changes", stopped_meanwhile)

    assert imports.apply_chunk(this.job_id) is False
    [each.finish(SECONDS) for each in stopping]

    assert (len(stopping), failures) == (1, [])
    this.refresh_from_db()
    this.job.refresh_from_db()
    assert states(this) == ["APPLIED", "WAITING"]
    assert (this.job.status, this.job.done, this.applied) == ("STOPPED", 1, 1)


@pytest.mark.django_db(transaction=True)
def test_a_copy_waits_for_what_another_has_still_to_index(
    owner, tenant, monkeypatch, settings
):
    """The first holds the product it wrote until its chunk ends. A second
    that counted it as done would hide it when the first is killed."""
    for sku in "ab":
        product(sku)
    this = uploaded(owner, file_of(*(line(sku, mpn="M") for sku in "ab")))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    real, failures, others = imports._apply_row, [], []

    def second_copy() -> None:
        bind_store_tenant(tenant)
        imports.apply_chunk(this.job_id)

    def killed_after_the_first(*args):
        # The second copy runs the real one.
        monkeypatch.setattr(imports, "_apply_row", real)
        assert real(*args) is True
        others.append(in_thread(second_copy, failures))
        assert others[0].blocked_within(SECONDS)
        _collector.get().clear()
        raise SystemExit

    with mock.patch("meili.batching.dispatch_on_commit") as queue:
        # Only now: nothing before is queued to a real search engine.
        settings.MEILISEARCH = {**settings.MEILISEARCH, "OFFLINE": False}
        monkeypatch.setattr(imports, "_apply_row", killed_after_the_first)
        with pytest.raises(SystemExit):
            imports.apply_chunk(this.job_id)
        others[0].finish(SECONDS)

    indexed = {
        pk
        for call in queue.call_args_list
        for pk in call.kwargs["kwargs"]["pks"]
    }
    assert failures == []
    assert set(
        Product.objects.filter(translations__pk__in=indexed).values_list(
            "sku", flat=True
        )
    ) == {"a", "b"}
    this.job.refresh_from_db()
    assert (this.job.status, this.job.done) == ("DONE", 2)


@pytest.mark.django_db(transaction=True)
def test_a_copy_that_waited_too_long_leaves_it_to_the_other(owner):
    product("a")
    this = uploaded(owner, file_of(line("a", mpn="M")))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )
    key = f"catalogue-apply:{connection.schema_name}:{this.job_id}"

    with lock_held_elsewhere(key):
        assert imports.apply_chunk(this.job_id) is False

    assert states(this) == ["WAITING"]
    assert imports.apply_chunk(this.job_id) is False
    assert states(this) == ["APPLIED"]


def test_a_week_to_put_it_back_starts_when_it_is_applied(owner, mug):
    this = uploaded(owner, file_of(line("mug", mpn="M")))
    CatalogueJob.objects.filter(pk=this.job_id).update(
        expires_at=timezone.now() + timedelta(hours=1)
    )

    this = apply_all(this, owner)

    assert this.job.expires_at > timezone.now() + timedelta(days=6)


def test_what_is_kept_after_a_week(owner, mug, private_root):
    done = apply_all(
        uploaded(owner, file_of(line("mug", mpn="M"), line("nope"))),
        owner,
        skip_errors=True,
    )
    looked_at = uploaded(owner, file_of(line("mug", mpn="N")))
    kept = uploaded(owner, file_of(line("mug", mpn="O")))
    CatalogueJob.objects.exclude(pk=kept.job_id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert len([path for path in private_root.rglob("*.*")]) == 4

    result = cleanup_catalogue_files.apply(headers=STORE).get()

    assert result["imports"] == {"purged": 2, "stranded": 0}
    assert [path.name for path in private_root.rglob("*.*")] == [
        f"{kept.job.uuid}.csv"
    ]
    done.refresh_from_db()
    assert (done.applied, done.with_errors, done.rows.count()) == (1, 1, 0)
    statuses = dict(CatalogueJob.objects.values_list("pk", "status"))
    assert statuses == {
        done.job_id: "DONE",
        looked_at.job_id: "EXPIRED",
        kept.job_id: "REVIEW",
    }


@pytest.mark.django_db(transaction=True)
class TestAppliedAsItsWeekEnds:
    """The nightly purge and Apply, at the same moment."""

    @pytest.fixture
    def over(self, owner) -> CatalogueImport:
        product("a")
        this = uploaded(owner, file_of(line("a", mpn="M")))
        CatalogueJob.objects.filter(pk=this.job_id).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        return this

    def test_apply_first(self, owner, over, private_root):
        failures: list[BaseException] = []
        with transaction.atomic():
            imports.start_applying(
                over.job_id, owner, skip_errors=False, may_set_cost=False
            )
            purging = in_thread(imports.purge, failures)
            assert purging.blocked_within(SECONDS)
        purging.finish(SECONDS)

        assert failures == []
        assert len(list(private_root.rglob("*.csv"))) == 1
        assert imports.apply_chunk(over.job_id) is False
        assert states(over) == ["APPLIED"]

    def test_the_purge_first(self, owner, over, monkeypatch):
        real, failures, applying = imports.catalogue_report_name, [], []

        def applied_meanwhile(this):
            applying.append(
                in_thread(
                    lambda: imports.start_applying(
                        over.job_id,
                        owner,
                        skip_errors=False,
                        may_set_cost=False,
                    ),
                    failures,
                )
            )
            assert applying[0].blocked_within(SECONDS)
            return real(this)

        monkeypatch.setattr(imports, "catalogue_report_name", applied_meanwhile)
        assert imports.purge() == {"purged": 1, "stranded": 0}
        applying[0].finish(SECONDS)

        [refused] = failures
        assert isinstance(refused, NotNow)
        assert str(refused.why) == "This import is not waiting to be applied."
        over.refresh_from_db()
        over.job.refresh_from_db()
        assert (over.is_busy, over.job.status) == (False, "EXPIRED")
