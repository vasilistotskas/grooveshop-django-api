"""Celery tasks for the contact app.

Handles asynchronous delivery of contact-form notification emails to
site administrators.  Keeping this out of the signal handler means the
HTTP response is never blocked by an SMTP round-trip and transient mail
failures are automatically retried.
"""

import logging
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from stat import S_ISREG

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils import timezone

from contact.models import Contact, ContactAttachment, Feedback
from contact.scanners import (
    ERROR,
    INFECTED,
    AttachmentScannerError,
    get_scanner,
)
from contact.storage import ATTACHMENT_FOLDER
from contact.utils import contact_retention_days
from core import celery_app
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_DB_ERRORS,
    TRANSIENT_ERRORS,
)
from core.store_settings import store_setting
from emails.send import send_email, was_sent

logger = logging.getLogger(__name__)

#: How long a file no row names is kept: an upload writes its file before the
#: row that names it commits, and after a restore of an older dump there is time
#: to restore a newer one, whose rows name the files written since.
UPLOAD_GRACE = timedelta(days=7)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_contact_notification_email_task(contact_id: int) -> bool:
    """Tell the store that someone filled in its contact form.

    Loads the Contact row by PK and mails the bound store's own staff
    (``team.contact_message``), NOT ``settings.ADMINS``. The mail is in the
    store's language and carries the submitter's address as ``Reply-To``:
    replying answers the customer.

    Returns True on success, False when the contact no longer exists or
    nothing was sent (the store has no address, or switched it off).
    """
    try:
        contact = Contact.objects.get(id=contact_id)
    except Contact.DoesNotExist:
        logger.warning(
            "send_contact_notification_email_task: Contact #%s not found",
            contact_id,
            extra={"contact_id": contact_id},
        )
        return False

    deliveries = send_email("team.contact_message", contact)
    if not was_sent(deliveries):
        logger.warning(
            "send_contact_notification_email_task: not sent (%s)",
            deliveries[0].status,
            extra={"contact_id": contact_id},
        )
        return False

    logger.info(
        "Contact notification email sent for Contact #%s",
        contact_id,
        extra={"contact_id": contact_id},
    )
    return True


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_feedback_notification_email_task(feedback_id: int) -> bool:
    """Tell the store that someone left feedback.

    Same shape as the contact-form notification (``team.feedback``): the
    store's staff, the store's language, and the submitter's address (when
    they gave one) as ``Reply-To``.

    Returns True on success, False when the feedback no longer exists or
    nothing was sent.
    """
    try:
        feedback = Feedback.objects.get(id=feedback_id)
    except Feedback.DoesNotExist:
        logger.warning(
            "send_feedback_notification_email_task: Feedback #%s not found",
            feedback_id,
            extra={"feedback_id": feedback_id},
        )
        return False

    deliveries = send_email("team.feedback", feedback)
    if not was_sent(deliveries):
        logger.warning(
            "send_feedback_notification_email_task: not sent (%s)",
            deliveries[0].status,
            extra={"feedback_id": feedback_id},
        )
        return False

    logger.info(
        "Feedback notification email sent for Feedback #%s",
        feedback_id,
        extra={"feedback_id": feedback_id},
    )
    return True


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=(AttachmentScannerError,),
    retry_backoff=True,
    retry_jitter=True,
)
def scan_contact_attachment(self, attachment_id: int) -> str:
    """Run the configured scanner over one uploaded attachment.

    Off the request path on purpose: an engine takes seconds and holds
    memory, and a visitor waiting on a progress bar must not be
    waiting on a signature database.

    Retries only ``AttachmentScannerError`` — a transport failure is
    worth trying again, a verdict is not.

    The last attempt records ``ERROR`` and returns instead of
    re-raising, and that early return is the whole point: with
    ``exc`` supplied, ``Task.retry`` re-raises the ORIGINAL exception
    once the limit is passed rather than raising
    ``MaxRetriesExceededError``, so without this the run would end as
    a plain task failure and the row would sit on ``PENDING`` forever.
    ``ERROR`` is not downloadable either — a scan that never completed
    is not a clean one — but it SAYS so, in the admin, next to the
    file.
    """
    attachment = ContactAttachment.objects.filter(pk=attachment_id).first()
    if attachment is None or not attachment.file:
        # Reaped or deleted between upload and scan — not an error.
        return "missing"

    scanner = get_scanner()
    try:
        with attachment.file.open("rb") as stream:
            verdict, detail = scanner.scan(stream, size=attachment.size)
    except AttachmentScannerError as exc:
        logger.warning(
            "Attachment %s scan failed on %s (attempt %s of %s): %s",
            attachment.uuid,
            scanner.code,
            self.request.retries + 1,
            self.max_retries + 1,
            exc,
        )
        if self.request.retries >= self.max_retries:
            _record_scan(attachment, ERROR, str(exc)[:255])
            return ERROR
        # Back to ``autoretry_for``, which owns the backoff.
        raise

    if verdict == INFECTED:
        # Keep the ROW as the audit record; drop the bytes. Nobody
        # needs a copy of malware in the private tree to know an
        # infected file was sent, and staff must not be able to
        # retrieve it by any later mistake.
        attachment.file.delete(save=False)
    _record_scan(attachment, verdict, detail[:255])
    return verdict


def _record_scan(attachment, verdict: str, detail: str) -> None:

    attachment.scan_status = verdict
    attachment.scan_detail = detail
    attachment.scanned_at = timezone.now()
    attachment.save(
        update_fields=["scan_status", "scan_detail", "scanned_at", "file"]
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def reap_unclaimed_attachments() -> int:
    """Delete uploads that were never attached to an enquiry.

    The two-step flow means a visitor can upload three files and close
    the tab. Those rows have ``contact=None`` and a
    ``claim_deadline``; past it they are abandoned bytes, and the
    private tree must not accumulate them.

    The bytes go with the row through
    ``contact.signals.delete_attachment_file``, so this only has to
    decide WHICH rows are abandoned. What that left behind goes here too
    (:func:`_remove_files_without_a_row`).
    """
    stale = ContactAttachment.objects.filter(
        contact__isnull=True, claim_deadline__lt=timezone.now()
    )
    reaped = 0
    for attachment in stale.iterator():
        attachment.delete()
        reaped += 1
    if reaped:
        logger.info("Reaped %s unclaimed contact attachments", reaped)
    _remove_files_without_a_row()
    return reaped


def _remove_files_without_a_row() -> None:
    """Remove the attachment files no row names any more.

    A deleted row's file goes right after the commit, which a crash or a
    storage failure at that moment can miss, and then nothing names it. A
    folder that cannot be read raises; one that is not there holds nothing to
    remove.
    """
    storage = ContactAttachment.file.field.storage
    assert isinstance(storage, FileSystemStorage)
    location = Path(storage.location)
    written_before = (timezone.now() - UPLOAD_GRACE).timestamp()
    files = set()
    for folder, _folders, names in (location / ATTACHMENT_FOLDER).walk(
        on_error=_raise_unless_missing
    ):
        for path in (folder / name for name in names):
            # Another sweep may have removed it since the folder was read.
            with suppress(FileNotFoundError):
                found = path.lstat()
                if S_ISREG(found.st_mode) and found.st_mtime < written_before:
                    files.add(path.relative_to(location).as_posix())
    named = ContactAttachment.objects.filter(file__in=files)
    without_a_row = files.difference(named.values_list("file", flat=True))
    for name in without_a_row:
        storage.delete(name)
    if without_a_row:
        logger.info(
            "Removed %s contact attachment files without a row",
            len(without_a_row),
        )


def _raise_unless_missing(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def purge_expired_attachment_files() -> int:
    """Drop the BYTES of attachments past the merchant's window.

    The row survives with its name, size, checksum and scan verdict —
    an enquiry stays legible, and an operator can still see that three
    drawings came with it — while the storage it costs goes to zero.
    That is storage limitation (GDPR art. 5(1)(e)) without destroying
    the business record.

    The window is a merchant setting, so a store that must keep tender
    documents for a year says so without a deploy.
    """
    days = int(store_setting("CONTACT_ATTACHMENTS_RETENTION_DAYS"))
    if days <= 0:
        return 0
    cutoff = timezone.now() - timedelta(days=days)
    expired = ContactAttachment.objects.filter(
        contact__isnull=False, created_at__lt=cutoff
    ).exclude(file="")
    purged = 0
    for attachment in expired.iterator():
        attachment.file.delete(save=False)
        attachment.save(update_fields=["file"])
        purged += 1
    if purged:
        logger.info("Purged bytes of %s expired contact attachments", purged)
    return purged


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
)
def purge_expired_contact_records() -> dict[str, int]:
    """Delete enquiries and feedback older than the store's retention period.

    One setting, ``CONTACT_RETENTION_DAYS``, covers both ``Contact`` and
    ``Feedback``: both are free text typed by a stranger and kept for no
    purpose beyond answering it (GDPR art. 5(1)(e) storage limitation).
    ``0`` keeps everything. Rows already older than the period when the
    setting first applies go on the first run.

    The deletes go through the ORM, never a raw statement, so deleting a
    ``Contact`` cascades to its ``ContactAttachment`` rows and
    ``contact.signals.delete_attachment_file`` removes their bytes.

    Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_contact_records`` and reads the
    period from the ACTIVE schema's setting, so one store's period never
    reaches another store's rows.
    """
    days = contact_retention_days()
    if days <= 0:
        return {"contacts": 0, "feedback": 0}
    cutoff = timezone.now() - timedelta(days=days)

    counts = {
        "contacts": delete_in_batches(
            Contact.objects.filter(created_at__lt=cutoff)
        ),
        "feedback": delete_in_batches(
            Feedback.objects.filter(created_at__lt=cutoff)
        ),
    }
    if any(counts.values()):
        logger.info(
            "Purged %s contact enquiries and %s feedback entries older "
            "than %s days",
            counts["contacts"],
            counts["feedback"],
            days,
        )
    return counts


@celery_app.task(base=MonitoredTask)
def rescan_pending_attachments() -> int:
    """Queue the scan of every attachment still ``PENDING`` past
    ``CONTACT_SCAN_PENDING_AFTER_MINUTES``.

    The upload queues its scan after the row commits
    (``dispatch_on_commit``). A broker outage is kept and published again by
    ``redispatch_deferred_tasks``, but a worker killed between the commit and
    the publish loses the dispatch, and the row would stay ``PENDING`` (and
    undownloadable) forever. The state is the guarantee: this sweep finds the
    rows by it. A scan already in flight finishes long before the threshold,
    and running one twice only records the same verdict twice.
    """
    cutoff = timezone.now() - timedelta(
        minutes=settings.CONTACT_SCAN_PENDING_AFTER_MINUTES
    )
    ids = list(
        ContactAttachment.objects.filter(
            scan_status=ContactAttachment.ScanStatus.PENDING,
            created_at__lte=cutoff,
        )
        .exclude(file="")
        .order_by("id")
        .values_list("pk", flat=True)[: settings.CONTACT_SCAN_SWEEP_BATCH]
    )
    for pk in ids:
        scan_contact_attachment.apply_async(args=[pk])
    if ids:
        logger.warning(
            "Queued the scan of %s attachment(s) still pending", len(ids)
        )
    return len(ids)
