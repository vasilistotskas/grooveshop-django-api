"""One file is checked at a time, whichever store's it is: the next waits
without a worker, and says so."""

from __future__ import annotations

import signal
from contextlib import nullcontext
from datetime import timedelta
from unittest import mock

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.db import connection, transaction
from django.utils import timezone

from core.db.locks import LockTaken, held_across_calls, held_if_free
from product.catalogue import imports
from product.models import CatalogueImport, CatalogueImportRow, CatalogueJob
from product.tasks import check_catalogue_import
from tests.integration.product.catalogue.test_import_apply import (
    STORE,
    file_of,
    line,
    product,
)
from tests.integration.product.catalogue.uploads import (
    requested,
    rows_of,
    uploaded,
)
from tests.utils.concurrency import in_thread, lock_held_elsewhere
from tests.utils.staff import bind_store_tenant

pytestmark = pytest.mark.django_db(transaction=True)

SECONDS = 10


@pytest.fixture
def job(owner) -> CatalogueJob:
    product("a")
    return requested(owner, file_of(line("a", mpn="M")))


def queued_by_the_task(job: CatalogueJob) -> list[tuple]:
    with mock.patch("product.tasks.dispatch_on_commit") as dispatch:
        check_catalogue_import.apply(
            args=[job.pk], headers=STORE, throw=True
        ).get()
    return [(call.args, call.kwargs) for call in dispatch.call_args_list]


def status(job: CatalogueJob) -> tuple[str, int, bool]:
    this = CatalogueImport.objects.select_related("job").get(job=job)
    return this.job.status, this.rows.count(), this.is_busy


def test_the_next_waits_and_comes_back(job):
    with lock_held_elsewhere(imports.CHECK_TURN):
        assert queued_by_the_task(job) == [
            ((check_catalogue_import, [job.pk]), {"countdown": 15.0})
        ]
        assert status(job) == ("PENDING", 0, True)

    assert queued_by_the_task(job) == []
    assert status(job) == ("REVIEW", 1, False)


def test_who_waits_is_never_given_up_on(job):
    CatalogueImport.objects.update(resumed=imports.MAX_RESUMES)
    CatalogueJob.objects.update(
        updated_at=timezone.now() - imports.STALLED_AFTER - timedelta(seconds=1)
    )

    with (
        lock_held_elsewhere(imports.CHECK_TURN),
        pytest.raises(imports.NotItsTurn),
    ):
        imports.check(job.pk)

    assert imports.stalled() == []
    assert CatalogueImport.objects.get().resumed == 0
    assert status(job) == ("PENDING", 0, True)


def test_a_check_that_was_cut_waits_like_one_that_never_started(
    job, monkeypatch
):
    monkeypatch.setattr(imports, "settle", mock.Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        imports.check(job.pk)
    monkeypatch.undo()
    assert status(job) == ("RUNNING", 1, True)

    with (
        lock_held_elsewhere(imports.CHECK_TURN),
        pytest.raises(imports.NotItsTurn),
    ):
        imports.check(job.pk)
    assert status(job)[0] == "PENDING"

    assert imports.check(job.pk) is True
    assert CatalogueImportRow.objects.count() == 1


def test_a_second_copy_leaves_the_file_that_is_being_checked_alone(
    job, tenant, monkeypatch
):
    real, failures, seen = imports._read, [], []

    def second_copy() -> None:
        bind_store_tenant(tenant)
        seen.append(imports.check(job.pk))

    def another_comes(this):
        copy = in_thread(second_copy, failures)
        assert copy.blocked_within(SECONDS)
        copies.append(copy)
        assert status(job)[0] == "RUNNING"
        real(this)

    copies: list = []
    monkeypatch.setattr(imports, "_read", another_comes)

    assert imports.check(job.pk) is True
    [copy] = copies
    copy.finish(SECONDS)

    assert (seen, failures) == ([False], [])
    assert status(job) == ("REVIEW", 1, False)


def test_a_copy_that_comes_after_the_check_does_not_come_back(job):
    imports.check(job.pk)

    with lock_held_elsewhere(imports.CHECK_TURN):
        assert queued_by_the_task(job) == []

    assert status(job) == ("REVIEW", 1, False)


@pytest.mark.parametrize("error", [RuntimeError, SystemExit])
def test_a_check_that_fails_frees_the_turn(job, monkeypatch, error):
    monkeypatch.setattr(imports, "_read", mock.Mock(side_effect=error))
    with pytest.raises(error):
        imports.check(job.pk)

    taken: list[bool] = []

    def another_store() -> None:
        with held_if_free(imports.CHECK_TURN):
            taken.append(True)

    failures: list[BaseException] = []
    in_thread(another_store, failures).finish(SECONDS)
    assert (taken, failures) == ([True], [])


def test_the_turn_of_a_worker_that_dies_is_free(job):
    failures: list[BaseException] = []

    def dies() -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                [imports.CHECK_TURN],
            )
        # ``in_thread`` closes the session without giving the lock back.

    in_thread(dies, failures).finish(SECONDS)

    assert failures == []
    assert imports.check(job.pk) is True


def test_apply_does_not_wait_for_a_check(owner):
    product("a")
    this = uploaded(owner, file_of(line("a", mpn="M")))
    imports.start_applying(
        this.job_id, owner, skip_errors=False, may_set_cost=False
    )

    with lock_held_elsewhere(imports.CHECK_TURN):
        imports.apply_chunk(this.job_id)

    assert [row.state for row in rows_of(this)] == ["APPLIED"]


def test_a_lock_that_is_taken_is_not_waited_for():
    with (
        lock_held_elsewhere("a key of its own"),
        pytest.raises(LockTaken),
        held_if_free("a key of its own"),
    ):
        pass
    with held_if_free("a key of its own"):
        pass


@pytest.mark.parametrize("within", [nullcontext, transaction.atomic])
def test_a_check_out_of_time_inside_a_query_ends_for_good(
    job, monkeypatch, within
):
    """The signal of the time limit leaves the session in the middle of a
    statement. Left at work, the check would be tried again and hold the turn
    of every store as long each time."""

    def out_of_time(*_args) -> None:
        raise SoftTimeLimitExceeded

    def reads_for_long(_this) -> None:
        signal.setitimer(signal.ITIMER_REAL, 0.3)
        with within(), connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(3)")

    before = signal.signal(signal.SIGALRM, out_of_time)
    monkeypatch.setattr(imports, "_read", reads_for_long)
    try:
        with pytest.raises(SoftTimeLimitExceeded):
            check_catalogue_import.apply(
                args=[job.pk], headers=STORE, throw=True
            )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)

    job.refresh_from_db()
    assert (job.status, job.error_code) == ("FAILED", "UNEXPECTED")
    assert CatalogueImport.objects.get(job=job).is_busy is False
    failures: list[BaseException] = []

    def another_store() -> None:
        # A transaction that is cut ends with its statement.
        with held_across_calls(imports.CHECK_TURN):
            pass

    in_thread(another_store, failures).finish(SECONDS)
    assert failures == []
