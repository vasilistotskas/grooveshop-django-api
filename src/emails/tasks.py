"""The email log's retention sweep, the provider events and the owners'
notice about a suppressed inbox."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django import db
from django.utils import timezone

from core import celery_app
from core.db import locks
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_DB_ERRORS,
    is_permanent_failure,
)
from core.store_settings import store_setting
from emails import events, inboxes
from emails import send as email_send
from emails.emails import SUPPRESSED_KEY
from emails.events import EmailLogNotFound, RemovalIncomplete, route
from emails.models import EmailLog, EmailSuppression
from emails.status import Status

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_email_logs() -> dict[str, int]:
    """Delete ``EmailLog`` rows older than ``EMAIL_LOG_RETENTION_DAYS``.

    The log of the ACTIVE schema: a store's through
    ``tenant.tasks.fanout_purge_expired_email_logs`` with that store's
    setting, the platform's own in public with the setting stored there.
    ``0`` keeps every row. Events go with their row (cascade); suppressions
    are protective records and stay until removed.
    """
    days = int(store_setting("EMAIL_LOG_RETENTION_DAYS"))
    if days <= 0:
        return {"deleted": 0}
    cutoff = timezone.now() - timedelta(days=days)
    deleted = delete_in_batches(EmailLog.objects.filter(created_at__lt=cutoff))
    if deleted:
        logger.info(
            "Purged %s email log rows older than %s days", deleted, days
        )
    return {"deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    max_retries=4,
    autoretry_for=(EmailLogNotFound, *TRANSIENT_DB_ERRORS),
    retry_backoff=5,
    retry_jitter=True,
)
def process_provider_event(svix_id: str, payload: dict) -> bool:
    """Apply one verified provider event (``emails.events.route``), in the
    form the receiver queues (``emails.events.queued_form``): no address,
    since a task's arguments reach its failure log and stored result.

    Runs in the schema of the host that received it. A row that is not there
    yet is retried a few times, because a fast event can beat the send's
    write of the provider id; one that never appears (purged, or foreign)
    ends as a recorded task failure.
    """
    return route(svix_id, payload)


@celery_app.task(
    base=MonitoredTask,
    max_retries=4,
    autoretry_for=(RemovalIncomplete, *TRANSIENT_DB_ERRORS),
    retry_backoff=5,
    retry_jitter=True,
)
def apply_suppression_removal(address_hash: str, removed_at: str) -> None:
    """Apply a verified ``suppression.removed`` (``emails.events.removed``)
    for the address with this hash, removed at *removed_at* (ISO 8601).

    Runs in the schema of the host that received it, which says whose team
    removed it. Its arguments hold the hash, never the address. A removal
    that some schemas could not apply (``RemovalIncomplete``) is retried,
    every schema cleared again, and ends as a recorded failure naming those
    schemas if they keep failing.
    """
    events.removed(address_hash, datetime.fromisoformat(removed_at))


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def tell_owners_inbox_suppressed(suppression_id: int) -> str:
    """Email the store's owners that one of its inboxes is suppressed
    (``emails.inboxes``), at most once per
    ``EMAIL_INBOX_NOTICE_INTERVAL_HOURS``. Returns each owner's outcome.

    Runs in the store's schema. Under a lock on the row, so two copies of
    the task (or two tasks queued by two skips) send once: the row is read
    again (it may have been lifted, or the store may have changed the
    address), the interval is checked, and each owner is sent the notice on
    its own through ``send_email``, so one owner's refused mailbox (a
    permanent failure) does not keep the notice from the next.
    ``owner_notified_at`` is stamped only after that, and only when an owner
    was sent it: a run that sent nobody (every owner suppressed, no owner)
    leaves the notice due. A transient failure is raised once every owner
    was tried, unstamped, so the retry sends it: the owners already sent it
    are not sent it twice (``send_email`` keys each delivery on the task id),
    and a worker that dies mid-run leaves the notice due in the same way.
    """
    lock = f"emails:inbox-notice:{db.connection.schema_name}:{suppression_id}"
    with locks.held_across_calls(lock):
        row = EmailSuppression.objects.filter(pk=suppression_id).first()
        if row is None:
            return "lifted"
        inbox = inboxes.inbox_of(row)
        if inbox is None:
            return "not_an_inbox"
        if not inboxes.notice_due(row, timezone.now()):
            return "told_recently"
        outcomes, transient = _tell_each_owner(inbox)
        if transient is not None:
            raise transient
        if Status.SENT in outcomes:
            EmailSuppression.objects.filter(pk=row.pk).update(
                owner_notified_at=timezone.now()
            )
    return ", ".join(str(outcome) for outcome in outcomes)


def _tell_each_owner(
    inbox: inboxes.SuppressedInbox,
) -> tuple[list[str], Exception | None]:
    """Each owner's outcome (a ``Status``, ``failed`` when it raised) and
    the first transient failure, if any, for the task to retry. With no
    owner, one ``send_email`` call logs the ``skipped_no_recipient`` row."""
    recipients = inboxes.owners(inbox)
    if not recipients:
        return [
            each.status for each in email_send.send_email(SUPPRESSED_KEY, inbox)
        ], None
    outcomes: list[str] = []
    transient: Exception | None = None
    for recipient in recipients:
        try:
            [delivery] = email_send.send_email(
                SUPPRESSED_KEY, inbox, recipient=recipient
            )
        except Exception as error:
            # Logged and on the owner's EmailLog row by ``send_email``.
            outcomes.append(Status.FAILED)
            if not is_permanent_failure(error) and transient is None:
                transient = error
            continue
        outcomes.append(delivery.status)
    return outcomes, transient
