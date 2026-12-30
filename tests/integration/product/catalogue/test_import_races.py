"""An import beside another session: a copy of its task, who stops it, the
nightly purge, a product someone holds."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import psycopg
import pytest
from django.db import connection, transaction
from django.utils import timezone

from meili.batching import _collector
from product.catalogue import imports, locks, purging
from product.catalogue.imports import NotNow
from product.models import (
    CatalogueImport,
    CatalogueJob,
    Product,
    ProductCategory,
)
from tests.integration.product.catalogue.test_import_apply import (
    file_of,
    line,
    product,
    states,
)
from tests.integration.product.catalogue.uploads import (
    apply_all,
    csv_file,
    rows_of,
    undo_of,
    uploaded,
)
from tests.utils.concurrency import in_thread, lock_held_elsewhere
from tests.utils.staff import bind_store_tenant

#: As long as another session's part of a race may take.
SECONDS = 10


@pytest.mark.django_db(transaction=True)
def test_a_product_that_stays_locked(owner, monkeypatch):
    monkeypatch.setattr(locks, "LOCK_WAIT_MS", 200)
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
        collector = _collector.get()
        assert collector is not None
        collector.clear()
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
            other = in_thread(purging.purge, failures)
            assert other.blocked_within(SECONDS)
        other.finish(SECONDS)

        assert failures == []
        assert len(list(private_root.rglob("*.csv"))) == 1
        assert imports.apply_chunk(over.job_id) is False
        assert states(over) == ["APPLIED"]

    def test_the_purge_first(self, owner, over, monkeypatch):
        real, failures, applying = purging.catalogue_report_name, [], []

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

        monkeypatch.setattr(purging, "catalogue_report_name", applied_meanwhile)
        assert purging.purge() == {"purged": 1, "stranded": 0}
        applying[0].finish(SECONDS)

        [refused] = failures
        assert isinstance(refused, NotNow)
        assert str(refused.why) == "This import is not waiting to be applied."
        over.refresh_from_db()
        over.job.refresh_from_db()
        assert (over.is_busy, over.job.status) == (False, "EXPIRED")


@pytest.mark.django_db(transaction=True)
def test_an_undo_waits_for_the_tree_without_its_category(
    owner, tenant, monkeypatch
):
    """Staff delete the category above the one the import made, at the same
    moment: each would hold what the other wants next."""
    monkeypatch.setattr(locks, "LOCK_WAIT_MS", SECONDS * 1000)
    product("mug")
    this = apply_all(
        uploaded(
            owner,
            csv_file(["sku", "category"], ["mug", "Σπίτι > Κουζίνα"]),
            create_structure=True,
        ),
        owner,
    )
    made = ProductCategory.objects.filter(parent__isnull=False)
    kitchen = made.get()
    undo = undo_of(this, owner)
    failures: list[BaseException] = []

    def undoing() -> None:
        bind_store_tenant(tenant)
        apply_all(undo, owner)

    with transaction.atomic():
        ProductCategory.lock_tree()
        other = in_thread(undoing, failures)
        assert other.blocked_within(SECONDS), failures
        list(made.select_for_update(nowait=True))
        kitchen.parent.delete()
    other.finish(SECONDS)

    assert failures == []
    assert set(undo.names.values_list("state", flat=True)) == {"REMOVED"}
    assert not made.exists()
