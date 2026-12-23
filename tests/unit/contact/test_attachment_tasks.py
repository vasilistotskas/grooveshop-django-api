"""Scanning, and the two sweeps that keep the private tree bounded.

The invariants worth protecting here:

* A verdict that never arrived is not a clean one.
* INFECTED keeps the ROW and drops the BYTES.
* An abandoned upload does not outlive its claim window.
* Retention drops the bytes and keeps the record.
"""

from __future__ import annotations

import hashlib
import os
from datetime import timedelta
from pathlib import Path
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.core import mail
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from extra_settings.models import Setting

from contact.factories import ContactFactory
from contact.models import ContactAttachment
from contact.scanners import (
    CLEAN,
    ERROR,
    INFECTED,
    SKIPPED,
    AttachmentScannerError,
    AttachmentScannerInterface,
)
from contact.tasks import (
    UPLOAD_GRACE,
    purge_expired_attachment_files,
    reap_unclaimed_attachments,
    rescan_pending_attachments,
    scan_contact_attachment,
    send_contact_notification_email_task,
)
from tests.unit.contact.conftest import pdf_bytes
from tests.utils.receipt_movement import deferred_on_commit

pytestmark = [pytest.mark.django_db, pytest.mark.assert_english]


def make_attachment(
    *,
    contact=None,
    payload: bytes | None = None,
    claim_in: timedelta = timedelta(hours=6),
    created_at=None,
    original_name: str = "plan.pdf",
    **extra,
):
    payload = pdf_bytes(64) if payload is None else payload
    attachment = ContactAttachment(
        contact=contact,
        original_name=original_name,
        content_type="application/pdf",
        size=len(payload),
        checksum=hashlib.sha256(payload).hexdigest(),
        claim_deadline=timezone.now() + claim_in,
        **extra,
    )
    attachment.file.save("plan.pdf", ContentFile(payload), save=False)
    attachment.save()
    if created_at is not None:
        # ``auto_now_add`` ignores what the constructor was given.
        ContactAttachment.objects.filter(pk=attachment.pk).update(
            created_at=created_at
        )
        attachment.refresh_from_db()
    return attachment


def _written_long_ago(path: Path) -> None:
    then = (timezone.now() - UPLOAD_GRACE).timestamp() - 1
    os.utime(path, (then, then))


class _Verdict(AttachmentScannerInterface):
    code = "test-verdict"

    def __init__(self, verdict, detail="because"):
        self.verdict = verdict
        self.detail = detail
        self.seen = b""

    def scan(self, stream, *, size):
        self.seen = stream.read()
        return self.verdict, self.detail


class _Broken(AttachmentScannerInterface):
    code = "test-broken"

    def __init__(self):
        self.calls = 0

    def scan(self, stream, *, size):
        self.calls += 1
        raise AttachmentScannerError("daemon went away")


def _with_scanner(scanner):
    return mock.patch("contact.tasks.get_scanner", return_value=scanner)


class TestScanContactAttachment:
    def test_a_clean_verdict_is_recorded_and_downloadable(self, private_tree):
        attachment = make_attachment()
        scanner = _Verdict(CLEAN, "stream: OK")

        with _with_scanner(scanner):
            assert scan_contact_attachment(attachment.pk) == CLEAN

        attachment.refresh_from_db()
        assert attachment.scan_status == ContactAttachment.ScanStatus.CLEAN
        assert attachment.scan_detail == "stream: OK"
        assert attachment.scanned_at is not None
        assert attachment.is_downloadable() is True
        # The engine saw the stored bytes, not a claim about them.
        assert scanner.seen == pdf_bytes(64)

    def test_the_null_default_records_skipped(self, private_tree):
        """No engine configured: honest, and still downloadable."""
        attachment = make_attachment()
        assert scan_contact_attachment(attachment.pk) == SKIPPED
        attachment.refresh_from_db()
        assert attachment.scan_status == ContactAttachment.ScanStatus.SKIPPED
        assert "No scanner configured" in attachment.scan_detail
        assert attachment.is_downloadable() is True

    def test_infected_keeps_the_row_and_drops_the_bytes(self, private_tree):
        attachment = make_attachment()
        stored = private_tree.rglob("*.pdf")
        assert any(stored)

        with _with_scanner(_Verdict(INFECTED, "Eicar FOUND")):
            assert scan_contact_attachment(attachment.pk) == INFECTED

        attachment.refresh_from_db()
        assert attachment.scan_status == ContactAttachment.ScanStatus.INFECTED
        assert attachment.scan_detail == "Eicar FOUND"
        assert not attachment.file
        # The record of what arrived survives.
        assert attachment.original_name == "plan.pdf"
        assert attachment.size == len(pdf_bytes(64))
        assert attachment.is_downloadable() is False
        assert list(private_tree.rglob("*.pdf")) == []

    def test_a_transport_failure_asks_to_be_retried(self, private_tree):
        """A daemon that went away is worth trying again, not a verdict."""
        attachment = make_attachment()

        with _with_scanner(_Broken()):
            with pytest.raises(Retry):
                scan_contact_attachment.apply(args=[attachment.pk]).get()

        attachment.refresh_from_db()
        # Still PENDING: nothing has said anything about this file.
        assert attachment.scan_status == ContactAttachment.ScanStatus.PENDING
        assert attachment.is_downloadable() is False

    def test_the_last_attempt_records_error_instead_of_failing(
        self, private_tree
    ):
        """The terminal state must be a VERDICT ROW, not a dead task.

        ``Task.retry(exc=...)`` re-raises the original exception once
        the limit is passed, so a task that simply let the error
        through would leave the row on PENDING for good. Simulated by
        entering with the retry counter already spent, because eager
        execution raises ``Retry`` rather than looping.
        """
        attachment = make_attachment()
        spent = scan_contact_attachment.max_retries

        with _with_scanner(_Broken()):
            result = scan_contact_attachment.apply(
                args=[attachment.pk], retries=spent
            )

        assert result.get() == ERROR
        attachment.refresh_from_db()
        assert attachment.scan_status == ContactAttachment.ScanStatus.ERROR
        assert "daemon went away" in attachment.scan_detail
        assert attachment.is_downloadable() is False
        # The bytes are KEPT: nothing said they were bad.
        assert attachment.file

    def test_a_row_reaped_before_the_scan_is_not_an_error(self, private_tree):
        assert scan_contact_attachment(999_999) == "missing"

    def test_a_row_whose_bytes_are_gone_is_not_an_error(self, private_tree):
        attachment = make_attachment()
        attachment.file.delete(save=True)
        assert scan_contact_attachment(attachment.pk) == "missing"

    def test_the_detail_is_truncated_to_the_column(self, private_tree):
        attachment = make_attachment()
        with _with_scanner(_Verdict(CLEAN, "x" * 900)):
            scan_contact_attachment(attachment.pk)
        attachment.refresh_from_db()
        assert len(attachment.scan_detail) == 255


class TestReapUnclaimedAttachments:
    def test_an_abandoned_upload_goes_with_its_bytes(self, private_tree):
        make_attachment(claim_in=timedelta(hours=-1))

        assert reap_unclaimed_attachments() == 1

        assert ContactAttachment.objects.count() == 0
        assert list(private_tree.rglob("*.pdf")) == []

    def test_an_upload_still_inside_its_window_is_left_alone(
        self, private_tree
    ):
        make_attachment(claim_in=timedelta(hours=1))
        assert reap_unclaimed_attachments() == 0
        assert ContactAttachment.objects.count() == 1

    def test_a_claimed_upload_is_never_reaped(self, private_tree):
        """Even long past the deadline: it belongs to an enquiry now."""
        make_attachment(contact=ContactFactory(), claim_in=timedelta(days=-30))
        assert reap_unclaimed_attachments() == 0
        assert ContactAttachment.objects.count() == 1


class TestTheFileOfADeletedRow:
    """The invariant the reaper, the retention sweep, an erasure and a staff
    delete all lean on, asserted on its own."""

    @pytest.fixture(autouse=True)
    def _real_commits(self, monkeypatch):
        monkeypatch.setattr(transaction, "on_commit", deferred_on_commit)

    def test_it_goes_once_the_deletion_committed(
        self, private_tree, django_capture_on_commit_callbacks
    ):
        attachment = make_attachment()

        with django_capture_on_commit_callbacks(execute=True):
            attachment.delete()
            assert len(list(private_tree.rglob("*.pdf"))) == 1

        assert list(private_tree.rglob("*.pdf")) == []

    def test_deleting_the_enquiry_cascades_to_it(
        self, private_tree, django_capture_on_commit_callbacks
    ):
        contact = ContactFactory()
        make_attachment(contact=contact)

        with django_capture_on_commit_callbacks(execute=True):
            contact.delete()

        assert ContactAttachment.objects.count() == 0
        assert list(private_tree.rglob("*.pdf")) == []

    def test_a_deletion_that_rolls_back_keeps_it(
        self, private_tree, django_capture_on_commit_callbacks
    ):
        attachment = make_attachment()

        with (
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            pytest.raises(RuntimeError),
            transaction.atomic(),
        ):
            attachment.delete()
            raise RuntimeError

        assert callbacks == []
        kept = ContactAttachment.objects.get()
        assert kept.file.storage.exists(kept.file.name)

    def test_a_storage_that_fails_leaves_it_to_the_hourly_run(
        self, private_tree, django_capture_on_commit_callbacks
    ):
        attachment = make_attachment()

        with (
            mock.patch.object(Path, "unlink", side_effect=PermissionError),
            django_capture_on_commit_callbacks(execute=True),
        ):
            attachment.delete()

        assert ContactAttachment.objects.count() == 0
        (left,) = private_tree.rglob("*.pdf")
        reap_unclaimed_attachments()
        assert left.exists()
        _written_long_ago(left)
        reap_unclaimed_attachments()
        assert not left.exists()


class TestFilesWithoutARow:
    def test_a_file_its_row_names_is_kept(self, private_tree):
        make_attachment(contact=ContactFactory())
        (kept,) = private_tree.rglob("*.pdf")
        _written_long_ago(kept)

        reap_unclaimed_attachments()

        assert kept.exists()

    def test_nothing_outside_the_attachments_is_touched(self, private_tree):
        make_attachment(contact=ContactFactory())
        (stored,) = private_tree.rglob("*.pdf")
        receipt = stored.parents[3] / "receipts" / "1.pdf"
        receipt.parent.mkdir()
        receipt.write_bytes(b"x")
        _written_long_ago(receipt)

        reap_unclaimed_attachments()

        assert receipt.exists()

    def test_a_link_is_no_file_of_ours(self, private_tree, tmp_path):
        make_attachment(contact=ContactFactory())
        (stored,) = private_tree.rglob("*.pdf")
        target = tmp_path / "elsewhere"
        target.mkdir()
        _written_long_ago(target)
        (stored.parent / "folder").symlink_to(target)
        (stored.parent / "dangling").symlink_to(tmp_path / "nothing")

        reap_unclaimed_attachments()

        assert target.is_dir()

    def test_a_file_removed_meanwhile_does_not_end_the_run(self, private_tree):
        make_attachment(contact=ContactFactory())
        (stored,) = private_tree.rglob("*.pdf")
        orphan = stored.with_name("orphan.pdf")
        orphan.write_bytes(b"x")
        _written_long_ago(orphan)
        real = Path.lstat

        def lstat(path: Path) -> os.stat_result:
            if path == stored:
                raise FileNotFoundError(path)
            return real(path)

        with mock.patch.object(Path, "lstat", lstat):
            reap_unclaimed_attachments()

        assert not orphan.exists()

    def test_a_store_without_attachments_has_nothing_to_remove(
        self, private_tree
    ):
        assert reap_unclaimed_attachments() == 0

    def test_a_folder_that_cannot_be_read_fails_the_run(self, private_tree):
        make_attachment(contact=ContactFactory())

        with (
            mock.patch("os.scandir", side_effect=PermissionError),
            pytest.raises(PermissionError),
        ):
            reap_unclaimed_attachments()


class TestPurgeExpiredAttachmentFiles:
    def _aged(self, days: int):
        return make_attachment(
            contact=ContactFactory(),
            created_at=timezone.now() - timedelta(days=days),
        )

    def test_bytes_go_and_the_record_stays(self, private_tree, settings):
        Setting.objects.filter(
            name="CONTACT_ATTACHMENTS_RETENTION_DAYS"
        ).update(value_int=30)
        attachment = self._aged(days=45)

        assert purge_expired_attachment_files() == 1

        attachment.refresh_from_db()
        assert not attachment.file
        assert attachment.original_name == "plan.pdf"
        assert attachment.size == len(pdf_bytes(64))
        assert attachment.checksum
        assert list(private_tree.rglob("*.pdf")) == []

    def test_a_file_inside_the_window_is_kept(self, private_tree):
        Setting.objects.filter(
            name="CONTACT_ATTACHMENTS_RETENTION_DAYS"
        ).update(value_int=90)
        attachment = self._aged(days=10)

        assert purge_expired_attachment_files() == 0

        attachment.refresh_from_db()
        assert attachment.file

    def test_zero_days_keeps_files_indefinitely(self, private_tree):
        Setting.objects.filter(
            name="CONTACT_ATTACHMENTS_RETENTION_DAYS"
        ).update(value_int=0)
        self._aged(days=4000)
        assert purge_expired_attachment_files() == 0

    def test_an_unclaimed_upload_is_the_reapers_job_not_this_one(
        self, private_tree
    ):
        Setting.objects.filter(
            name="CONTACT_ATTACHMENTS_RETENTION_DAYS"
        ).update(value_int=1)
        make_attachment(created_at=timezone.now() - timedelta(days=90))
        assert purge_expired_attachment_files() == 0

    def test_a_row_already_purged_is_not_purged_twice(self, private_tree):
        Setting.objects.filter(
            name="CONTACT_ATTACHMENTS_RETENTION_DAYS"
        ).update(value_int=1)
        self._aged(days=90)
        assert purge_expired_attachment_files() == 1
        assert purge_expired_attachment_files() == 0


class TestTheNotificationEmail:
    """Files are never mailed; staff are told they exist."""

    @pytest.fixture(autouse=True)
    def _english_store(self):
        with (
            mock.patch("emails.recipients.store_language", return_value="en"),
            mock.patch(
                "emails.recipients.store_operator_addresses",
                return_value=["admin@example.com"],
            ),
        ):
            yield

    def test_the_attachments_are_listed_with_their_scan_state(
        self, private_tree
    ):
        contact = ContactFactory()
        make_attachment(
            contact=contact,
            original_name="Σχέδιο Α1.pdf",
            scan_status=ContactAttachment.ScanStatus.SKIPPED,
        )
        make_attachment(
            contact=contact,
            original_name="specs.pdf",
            scan_status=ContactAttachment.ScanStatus.INFECTED,
        )
        mail.outbox.clear()

        assert send_contact_notification_email_task(contact.pk) is True

        body = mail.outbox[-1].body
        assert "2 attachments, download them in the admin" in body
        assert "Σχέδιο Α1.pdf" in body
        assert "Not scanned" in body
        assert "Infected" in body
        # The bytes themselves never leave the private tree.
        assert mail.outbox[-1].attachments == []

    def test_an_enquiry_with_no_files_says_nothing_about_them(
        self, private_tree
    ):
        contact = ContactFactory()
        mail.outbox.clear()

        send_contact_notification_email_task(contact.pk)

        assert "attachment" not in mail.outbox[-1].body


class TestRescanPending:
    """A scan whose dispatch was lost leaves the row ``PENDING``; the sweep
    finds it by state."""

    def test_only_a_stale_pending_attachment_is_queued(self, settings):
        old = timezone.now() - timedelta(
            minutes=settings.CONTACT_SCAN_PENDING_AFTER_MINUTES + 1
        )
        stale = make_attachment(created_at=old)
        make_attachment()  # recent: a scan may still be on its way
        make_attachment(
            created_at=old, scan_status=ContactAttachment.ScanStatus.CLEAN
        )

        with mock.patch.object(scan_contact_attachment, "apply_async") as queue:
            queued = rescan_pending_attachments()

        assert queued == 1
        queue.assert_called_once_with(args=[stale.pk])
