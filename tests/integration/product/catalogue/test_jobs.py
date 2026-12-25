"""The life of an export: asked for, written, emailed, deleted."""

from __future__ import annotations

import hashlib
import shutil
from datetime import timedelta
from smtplib import SMTPServerDisconnected
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.utils import timezone

from product.catalogue import jobs
from product.enum.catalogue import (
    CatalogueFileFormat,
    CatalogueJobError,
    CatalogueJobStatus,
)
from product.factories.product import ProductFactory
from product.models import CatalogueJob
from product.tasks import cleanup_catalogue_files, export_catalogue
from tests.integration.product.catalogue.files import cells_of, export

STORE = {"_schema_name": "catalogue_store"}
DEAD = 2 * jobs.STUCK_AFTER


@pytest.fixture
def job(owner) -> CatalogueJob:
    return jobs.request_export(
        owner,
        [ProductFactory(sku="A-1").pk],
        file_format=CatalogueFileFormat.CSV,
        with_cost_price=False,
        language="en",
    )


def run(job: CatalogueJob, **options):
    """The export's task as a worker runs it, in the store's schema."""
    return export_catalogue.apply(args=[job.pk], headers=STORE, **options)


def sweep() -> dict[str, int]:
    """What the nightly task did to the exports."""
    result = cleanup_catalogue_files.apply(headers=STORE).get()
    assert result.pop("imports") == {"purged": 0, "stranded": 0}
    return result


def files(private_root) -> list[str]:
    return sorted(
        str(path.relative_to(private_root))
        for path in private_root.rglob("*")
        if path.is_file()
    )


def aged(job: CatalogueJob, age: timedelta, **changes) -> None:
    CatalogueJob.objects.filter(pk=job.pk).update(
        updated_at=timezone.now() - age, **changes
    )


def test_the_task_writes_the_file_and_emails_who_asked(job, private_root):
    result = run(job).get()

    job.refresh_from_db()
    assert result == {"status": "success", "job_id": job.pk, "products": 1}
    assert job.status == CatalogueJobStatus.READY
    assert files(private_root) == [f"catalogue_store/catalogue/{job.uuid}.csv"]
    with job.file.open("rb") as file:
        content = file.read()
    assert job.file_size == len(content)
    assert job.sha256 == hashlib.sha256(content).hexdigest()
    assert (
        timedelta(days=6, hours=23)
        < job.expires_at - timezone.now()
        <= timedelta(days=7)
    )
    [message] = mail.outbox
    assert message.to == ["owner@example.com"]
    assert message.subject.endswith("Your catalogue file is ready")
    assert f"/admin/product/cataloguejob/{job.pk}/change/" in message.body
    assert "The file has 1 product." in message.body
    assert message.attachments == []


@pytest.mark.parametrize("change", [{"is_active": False}, {"email": ""}])
def test_nobody_to_email_leaves_the_file(job, owner, change):
    type(owner).objects.filter(pk=owner.pk).update(**change)

    run(job).get()

    job.refresh_from_db()
    assert job.status == CatalogueJobStatus.READY
    assert mail.outbox == []


def test_an_email_that_fails_is_sent_again_without_a_new_file(job):
    with (
        mock.patch(
            "product.tasks.send_email", side_effect=SMTPServerDisconnected
        ),
        pytest.raises((Retry, SMTPServerDisconnected)),
    ):
        run(job, throw=True)
    job.refresh_from_db()
    assert job.status == CatalogueJobStatus.READY

    with mock.patch.object(jobs, "write_export") as write:
        run(job, retries=1).get()

    write.assert_not_called()
    assert len(mail.outbox) == 1


def test_an_error_while_writing_leaves_nothing_and_can_be_retried(
    job, private_root
):
    with (
        mock.patch.object(jobs, "rows", side_effect=ValueError("broken")),
        pytest.raises(ValueError, match="broken"),
    ):
        run(job, throw=True)
    job.refresh_from_db()
    assert (job.status, job.error_code) == (
        CatalogueJobStatus.FAILED,
        CatalogueJobError.FAILED,
    )
    assert files(private_root) == []
    assert mail.outbox == []

    # A second copy of the task leaves a failed job alone; its retry does not.
    assert run(job).get()["status"] == "skipped"
    run(job, retries=1).get()
    job.refresh_from_db()
    assert (job.status, job.error_code) == (CatalogueJobStatus.READY, "")


def test_a_job_given_up_on_while_it_is_written_stores_nothing(
    job, private_root
):
    def give_up(*args):
        aged(job, DEAD)
        sweep()
        return iter([])

    with mock.patch.object(jobs, "rows", side_effect=give_up):
        result = run(job).get()

    job.refresh_from_db()
    assert result["status"] == "skipped"
    assert (job.status, job.error_code) == (
        CatalogueJobStatus.FAILED,
        CatalogueJobError.TIMED_OUT,
    )
    assert files(private_root) == []


def test_a_late_retry_leaves_a_job_the_sweep_gave_up_on(job, private_root):
    aged(job, DEAD, status=CatalogueJobStatus.RUNNING)
    assert sweep()["failed"] == 1

    result = run(job, retries=1).get()

    job.refresh_from_db()
    assert result == {"status": "skipped", "job_id": job.pk}
    assert (job.status, job.error_code) == (
        CatalogueJobStatus.FAILED,
        CatalogueJobError.TIMED_OUT,
    )
    assert files(private_root) == []


def test_a_job_given_up_on_stops_at_its_next_chunk(job):
    claimed = jobs.claim(job.pk, retrying=False)
    aged(job, DEAD, status=CatalogueJobStatus.FAILED)

    with pytest.raises(jobs.GivenUp):
        list(jobs._counted(claimed, iter([[]])))


def test_a_second_copy_that_finishes_later_stores_nothing(job, private_root):
    slow = jobs.claim(job.pk, retrying=False)
    run(job).get()
    before = CatalogueJob.objects.values().get(pk=job.pk)

    with pytest.raises(jobs.GivenUp):
        jobs.write_export(slow)

    assert CatalogueJob.objects.values().get(pk=job.pk) == before
    assert len(files(private_root)) == 1


def test_a_second_copy_that_starts_does_not_undo_the_count(job):
    first = jobs.claim(job.pk, retrying=False)
    store = jobs._store

    def claimed_again_first(*args, **kwargs):
        jobs.claim(job.pk, retrying=False)
        return store(*args, **kwargs)

    with mock.patch.object(jobs, "_store", claimed_again_first):
        stored = jobs.write_export(first)

    job.refresh_from_db()
    assert (stored.done, job.done) == (1, 1)
    assert job.status == CatalogueJobStatus.READY


def test_a_file_a_dead_worker_left_is_replaced(job, private_root):
    left = private_root / f"catalogue_store/catalogue/{job.uuid}.csv"
    left.parent.mkdir(parents=True)
    left.write_text("half")

    run(job).get()

    job.refresh_from_db()
    assert files(private_root) == [str(left.relative_to(private_root))]
    assert [row["sku"] for row in cells_of(job)] == ["A-1"]


class TestSweep:
    def test_a_file_goes_after_its_week_and_its_row_stays(
        self, owner, private_root
    ):
        old = export(owner, [ProductFactory()])
        new = export(owner, [ProductFactory()])
        CatalogueJob.objects.filter(pk=old.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        result = sweep()

        old.refresh_from_db()
        assert result == {"expired": 1, "failed": 0, "stranded": 0}
        assert (old.status, old.file.name) == (CatalogueJobStatus.EXPIRED, "")
        assert files(private_root) == [
            f"catalogue_store/catalogue/{new.uuid}.xlsx"
        ]

    def test_a_dead_job_fails_and_loses_what_it_wrote(self, job, private_root):
        left = private_root / f"catalogue_store/catalogue/{job.uuid}.csv"
        left.parent.mkdir(parents=True)
        left.write_text("half")
        aged(job, DEAD, status=CatalogueJobStatus.RUNNING)

        result = sweep()

        job.refresh_from_db()
        assert result == {"expired": 0, "failed": 1, "stranded": 0}
        assert (job.status, job.error_code) == (
            CatalogueJobStatus.FAILED,
            CatalogueJobError.TIMED_OUT,
        )
        assert files(private_root) == []

    def test_a_job_at_work_is_left_alone(self, job):
        aged(job, jobs.STUCK_AFTER - timedelta(minutes=1))

        assert sweep() == {
            "expired": 0,
            "failed": 0,
            "stranded": 0,
        }

    def test_a_file_that_cannot_be_deleted_keeps_its_row(self, owner):
        old = export(owner, [ProductFactory()])
        CatalogueJob.objects.filter(pk=old.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        with mock.patch.object(jobs, "_remove_file", side_effect=OSError):
            result = sweep()

        old.refresh_from_db()
        assert result == {"expired": 0, "failed": 0, "stranded": 1}
        assert old.status == CatalogueJobStatus.READY
        assert old.file.name

    def test_a_volume_that_is_away_keeps_the_row_for_its_file(
        self, owner, private_root
    ):
        old = export(owner, [ProductFactory()])
        CatalogueJob.objects.filter(pk=old.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        away = private_root.with_name("away")
        # Unmounted, its mount point stays: an empty folder.
        shutil.move(private_root, away)
        private_root.mkdir()

        while_away = sweep()
        private_root.rmdir()
        shutil.move(away, private_root)
        once_back = sweep()

        old.refresh_from_db()
        assert while_away == {"expired": 0, "failed": 0, "stranded": 1}
        assert once_back == {"expired": 1, "failed": 0, "stranded": 0}
        assert old.status == CatalogueJobStatus.EXPIRED
        assert files(private_root) == []

    def test_a_store_with_no_file_yet_can_fail_a_job(self, job, private_root):
        aged(job, DEAD)

        assert sweep() == {"expired": 0, "failed": 1, "stranded": 0}
        assert not private_root.exists()
