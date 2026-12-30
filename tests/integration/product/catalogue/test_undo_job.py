"""The life of an undo: who may ask for one and when, a worker that dies, a
message twice, Stop, and the end of the week (cases J of django#1253)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.db import IntegrityError, OperationalError, connection
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from order.inventory.stock import StockManager
from order.models.stock_log import StockLog
from product.catalogue import imports, purging, undoing, undoing_names
from product.catalogue.imports import NotNow
from product.models import Brand, CatalogueImport, CatalogueJob, Product
from product.tasks import (
    apply_catalogue_import,
    check_catalogue_import,
    cleanup_catalogue_files,
    resume_catalogue_imports,
)
from tests.integration.product.catalogue.test_import_apply import (
    STORE,
    file_of,
    line,
    product,
    states,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    requested,
    rows_of,
    undo_of,
    undone,
    uploaded,
)
from tests.utils.concurrency import in_thread, lock_held_elsewhere
from tests.utils.staff import bind_store_tenant
from vat.models import Vat

SECONDS = 10
NO_MORE = "can no longer be undone"


def stocks() -> list[int]:
    return list(Product.objects.order_by("sku").values_list("stock", flat=True))


def start(this: CatalogueImport, owner) -> None:
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=True
    )


def ask(this: CatalogueImport, owner) -> CatalogueJob:
    return imports.request_undo(this.job_id, owner, language="en")


@pytest.fixture
def applied(owner, monkeypatch) -> CatalogueImport:
    """Five products whose stock an import set from 8 to 1, in chunks of
    two."""
    monkeypatch.setattr(imports, "APPLY_CHUNK", 2)
    for number in range(5):
        product(f"p{number}")
    return apply_all(
        uploaded(owner, file_of(*(line(f"p{n}", stock=1) for n in range(5)))),
        owner,
    )


class TestWhatCanBeUndone:
    def test_one_that_was_stopped_half_way(self, owner, applied):
        """What it had written, and no more."""
        this = uploaded(
            owner, file_of(*(line(f"p{n}", mpn="M") for n in range(5)))
        )
        start(this, owner)
        imports.apply_chunk(this.job_id)
        imports.stop(this.job_id)

        undo = undone(this, owner)

        assert undo.rows_total == 2
        assert set(Product.objects.values_list("mpn", flat=True)) == {""}

    def test_not_one_that_was_not_applied(self, owner):
        product("p0")
        this = uploaded(owner, file_of(line("p0", mpn="M")))

        with pytest.raises(NotNow, match=NO_MORE):
            ask(this, owner)

    def test_not_one_that_changed_nothing(self, owner):
        product("p0")
        this = uploaded(owner, file_of(line("p0", mpn="M")))
        Product.objects.update(mpn="M")
        this = apply_all(this, owner)

        assert this.can_be_undone is False

    def test_not_one_that_was_undone_and_not_an_undo(self, owner, applied):
        undo = undone(applied, owner)

        for this in (applied, undo):
            with pytest.raises(NotNow, match=NO_MORE):
                ask(this, owner)

    def test_again_for_a_row_that_failed(self, owner, applied):
        """Another session held its product for too long: the next undo does
        that one alone, and then there is none."""
        real = undoing.save_values

        def held(product, *args, **kwargs):
            if product.sku == "p1":
                raise OperationalError from LockNotAvailable()
            real(product, *args, **kwargs)

        with mock.patch.object(undoing, "save_values", held):
            undo = undone(applied, owner)
        assert (undo.job.status, undo.failed) == ("DONE", 1)
        assert stocks() == [8, 1, 8, 8, 8]

        rest = undo_of(applied, owner)
        assert [row.code for row in rows_of(rest)] == ["p1"]
        apply_all(rest, owner)

        assert stocks() == [8] * 5
        assert applied.can_be_undone is False

    def test_again_for_a_name_that_failed(self, owner):
        product("p0", brand=None)
        this = apply_all(uploaded(owner, b"sku;brand\np0;One\n"), owner)

        def held(brand):
            raise OperationalError from LockNotAvailable()

        with mock.patch.object(Brand, "delete", held):
            undo = undone(this, owner)
        assert undo.job.status == "DONE"

        undone(this, owner)

        assert not Brand.objects.filter(name="One").exists()
        assert this.can_be_undone is False

    def test_not_after_its_week(self, owner, applied):
        CatalogueJob.objects.update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        with pytest.raises(NotNow, match=NO_MORE):
            ask(applied, owner)

    def test_not_while_another_import_is_at_work(self, owner, applied):
        requested(owner, file_of(line("p0", mpn="M")))

        with pytest.raises(NotNow, match="Another import"):
            ask(applied, owner)

        assert CatalogueJob.objects.count() == 2

    def test_no_import_starts_while_an_undo_is_at_work(self, owner, applied):
        ask(applied, owner)

        with pytest.raises(NotNow, match="Another import"):
            requested(owner, file_of(line("p0", mpn="M")))


class TestInterrupted:
    def test_killed_inside_a_chunk_it_goes_on_at_the_next_row(
        self, owner, applied
    ):
        undo = undo_of(applied, owner)
        start(undo, owner)
        real, calls = undoing.save_values, []

        def die_on_the_second(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise SystemExit
            real(*args, **kwargs)

        with (
            mock.patch.object(undoing, "save_values", die_on_the_second),
            pytest.raises(SystemExit),
        ):
            imports.apply_chunk(undo.job_id)
        assert states(undo) == ["APPLIED", *["WAITING"] * 4]
        assert stocks() == [8, 1, 1, 1, 1]

        while imports.apply_chunk(undo.job_id):
            pass

        assert stocks() == [8] * 5
        assert (
            StockLog.objects.filter(reason_code="catalogue_undo").count() == 5
        )

    def test_a_row_given_twice_goes_back_once(self, owner, applied):
        undo = undo_of(applied, owner)
        start(undo, owner)
        ids = list(undo.rows.all().waiting().values_list("pk", flat=True)[:2])
        imports.apply_chunk(undo.job_id)

        for row_id in ids:
            imports._apply_row(
                undo, row_id, imports.Known(), undoing.pages_of(undo)
            )

        assert stocks() == [8, 8, 1, 1, 1]

    def test_out_of_time_it_goes_on_where_it_was(
        self, owner, applied, django_capture_on_commit_callbacks
    ):
        undo = undo_of(applied, owner)
        start(undo, owner)
        with (
            mock.patch.object(
                undoing, "save_values", side_effect=SoftTimeLimitExceeded
            ),
            pytest.raises(SoftTimeLimitExceeded),
        ):
            apply_catalogue_import.apply(
                args=[undo.job_id], headers=STORE, throw=True
            )
        CatalogueJob.objects.filter(pk=undo.job_id).update(
            updated_at=timezone.now()
            - imports.STALLED_AFTER
            - timedelta(seconds=1)
        )

        with django_capture_on_commit_callbacks(execute=True):
            resume_catalogue_imports.apply(headers=STORE).get()

        undo.job.refresh_from_db()
        assert (undo.job.status, stocks()) == ("DONE", [8] * 5)

    def test_after_stop_a_new_undo_does_the_rest(self, owner, applied):
        """What the first took back is not taken back again, whatever was
        sold since."""
        undo = undo_of(applied, owner)
        start(undo, owner)
        imports.apply_chunk(undo.job_id)
        imports.stop(undo.job_id)
        assert stocks() == [8, 8, 1, 1, 1]
        StockManager.adjust_stock(
            Product.objects.get(sku="p0"), -2, reason="an order"
        )

        rest = undo_of(applied, owner)
        assert [row.code for row in rows_of(rest)] == ["p2", "p3", "p4"]
        apply_all(rest, owner)

        assert stocks() == [6, 8, 8, 8, 8]

    def test_a_check_that_was_cut_starts_over(
        self, owner, applied, monkeypatch
    ):
        monkeypatch.setattr(undoing, "CHUNK", 2)
        job = ask(applied, owner)
        real, calls = undoing._planned, []

        def die_on_the_second(*args):
            calls.append(1)
            if len(calls) == 2:
                raise SystemExit
            return real(*args)

        with (
            mock.patch.object(undoing, "_planned", die_on_the_second),
            pytest.raises(SystemExit),
        ):
            imports.check(job.pk)

        assert imports.check(job.pk) is True

        undo = CatalogueImport.objects.get(job=job)
        assert [row.number for row in rows_of(undo)] == [2, 3, 4, 5, 6]
        assert imports.check(job.pk) is False

    def test_names_that_were_cut_go_with_the_next_task(self, owner):
        product("p0", brand=None)
        product("p1", brand=None)
        this = apply_all(
            uploaded(owner, b"sku;brand\np0;One\np1;Two\n"),
            owner,
        )
        undo = undo_of(this, owner)
        start(undo, owner)
        real, calls = Brand.delete, []

        def die_on_the_second(brand):
            calls.append(1)
            if len(calls) == 2:
                raise SystemExit
            return real(brand)

        imports.apply_chunk(undo.job_id)
        with (
            mock.patch.object(Brand, "delete", die_on_the_second),
            pytest.raises(SystemExit),
        ):
            imports.apply_chunk(undo.job_id)
        assert Brand.objects.filter(name__in=("One", "Two")).count() == 1

        while imports.apply_chunk(undo.job_id):
            pass

        undo.job.refresh_from_db()
        assert undo.job.status == "DONE"
        assert not Brand.objects.filter(name__in=("One", "Two")).exists()


class TestTheEndOfTheWeek:
    @staticmethod
    def over(*jobs: int) -> None:
        CatalogueJob.objects.filter(pk__in=jobs).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

    def test_an_undo_waits_no_longer_than_its_import(self, owner, applied):
        undo = undo_of(applied, owner)
        assert undo.job.expires_at == applied.job.expires_at
        self.over(applied.job_id, undo.job_id)

        with pytest.raises(NotNow, match=NO_MORE):
            start(undo, owner)
        result = cleanup_catalogue_files.apply(headers=STORE).get()

        assert result["imports"] == {"purged": 2, "stranded": 0}
        undo.job.refresh_from_db()
        assert (undo.job.status, undo.rows.count()) == ("EXPIRED", 0)
        assert cleanup_catalogue_files.apply(headers=STORE).get()[
            "imports"
        ] == {"purged": 0, "stranded": 0}

    def test_the_rows_stay_while_an_undo_is_at_work(self, owner, applied):
        undo = undo_of(applied, owner)
        start(undo, owner)
        self.over(applied.job_id)

        assert purging.purge() == {"purged": 0, "stranded": 0}
        while imports.apply_chunk(undo.job_id):
            pass

        assert stocks() == [8] * 5
        assert purging.purge() == {"purged": 1, "stranded": 0}


def test_an_undo_does_not_wait_for_a_file_that_is_checked(owner):
    """It has none."""
    product("p0")
    this = apply_all(uploaded(owner, file_of(line("p0", mpn="M"))), owner)
    job = ask(this, owner)

    with mock.patch.object(imports, "held_if_free", side_effect=AssertionError):
        check_catalogue_import.apply(
            args=[job.pk], headers=STORE, throw=True
        ).get()

    job.refresh_from_db()
    assert job.status == "REVIEW"


@pytest.mark.django_db(transaction=True)
class TestAtTheSameMoment:
    def test_an_order_and_the_removal_of_its_product(self, owner, tenant):
        """The order waits for the lock of the removal, and then finds that
        the product is gone: never a line of a product that is not there."""
        Vat.objects.get_or_create(value=24)
        this = apply_all(
            uploaded(owner, "sku;name_el;price;vat\ncup;Φ;10;24\n".encode()),
            owner,
        )
        undo = undo_of(this, owner)
        start(undo, owner)
        failures: list[BaseException] = []
        found: list[bool] = []

        def order() -> None:
            bind_store_tenant(tenant)
            with connection.cursor() as cursor:
                cursor.execute("BEGIN")
                cursor.execute(
                    "SELECT id FROM product_product WHERE sku = 'cup' "
                    "FOR UPDATE"
                )
                found.append(cursor.fetchone() is not None)
                cursor.execute("COMMIT")

        real, waiting = undoing.why_not_removed, []

        def ordered_meanwhile(*args):
            why = real(*args)
            waiting.append(in_thread(order, failures))
            assert waiting[0].blocked_within(SECONDS)
            return why

        with mock.patch.object(undoing, "why_not_removed", ordered_meanwhile):
            imports.apply_chunk(undo.job_id)
        waiting[0].finish(SECONDS)

        assert (failures, found) == ([], [False])

    def test_a_brand_someone_gives_to_a_product_as_it_goes(self, owner, tenant):
        """Their save waits for the removal and is then refused: never a
        product that silently lost the brand it was given."""
        product("mug", brand=None)
        other = product("other", brand=None)
        this = apply_all(uploaded(owner, b"sku;brand\nmug;New\n"), owner)
        undo = undo_of(this, owner)
        start(undo, owner)
        brand = Brand.objects.get(name="New")
        failures: list[BaseException] = []

        def gives() -> None:
            bind_store_tenant(tenant)
            Product.objects.filter(pk=other.pk).update(brand=brand)

        real, giving = undoing_names._why_it_stays, []

        def given_meanwhile(*args):
            why = real(*args)
            giving.append(in_thread(gives, failures))
            assert giving[0].blocked_within(SECONDS)
            return why

        with mock.patch.object(undoing_names, "_why_it_stays", given_meanwhile):
            while imports.apply_chunk(undo.job_id):
                pass
        giving[0].finish(SECONDS)

        [refused] = failures
        assert isinstance(refused, IntegrityError)
        other.refresh_from_db()
        assert other.brand is None
        assert not Brand.objects.filter(name="New").exists()

    def test_another_copy_of_the_check(self, owner):
        product("p0")
        this = apply_all(uploaded(owner, file_of(line("p0", mpn="M"))), owner)
        job = ask(this, owner)

        with lock_held_elsewhere(
            f"catalogue-check:{connection.schema_name}:{job.pk}"
        ):
            assert imports.check(job.pk) is False

        assert imports.check(job.pk) is True
