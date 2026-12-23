"""The email log's retention sweep, the provider events, and the owners'
and the platform operators' notices about a suppressed inbox."""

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
    is_sending_credentials_refused,
)
from core.store_settings import store_setting
from core.utils.tenant_urls import get_tenant_api_base_url
from emails import events, inboxes, optout
from emails import send as email_send
from emails.emails import SUPPRESSED_KEY
from emails.events import EmailLogNotFound, RemovalIncomplete, route
from emails.models import EmailLog, EmailSuppression
from emails.status import Status
from tenant.emails import StoreInboxSuppressed
from tenant.membership import bound_tenant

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
def tell_owners_inbox_suppressed(address_hash: str) -> str:
    """Email the store's owners that one of its inboxes (by its hash) is
    suppressed (``emails.inboxes``), each owner at most once per
    ``EMAIL_INBOX_NOTICE_INTERVAL_HOURS``. Returns each owner's outcome.

    Runs in the store's schema, under a lock on the inbox, so tasks queued
    by two skips, and a task's retries, tell each owner once: the inbox's
    holds are read again (it may have been lifted, or the store may have
    changed the address), and each owner is sent the notice on its own
    (one ``send_email`` per owner, so each owner's outcome is known),
    unless told within the interval (``inboxes.told_recently``); one owner's
    refused mailbox does not keep the notice from the next. Each owner's
    outcome is kept (``inboxes.mark_told``) as soon as it is final: sent,
    skipped (the owner's own address suppressed) or refused for good, which
    no attempt within the interval would change. A refusal of the sending
    credentials says nothing about the owner and marks nobody: the next task
    tries again. A transient failure is left unmarked and raised once every
    owner was tried, so the retry sends it to that owner alone; a worker that dies mid-run leaves the rest unmarked in the
    same way. A store with no owner to tell marks nobody.
    """
    lock = f"emails:inbox-notice:{db.connection.schema_name}:{address_hash}"
    with locks.held_across_calls(lock):
        row = inboxes.oldest_hold(address_hash)
        if row is None:
            return "lifted"
        inbox = inboxes.inbox_of(row)
        if inbox is None:
            return "not_an_inbox"
        outcomes, transient = _tell_each_owner(inbox)
    if transient is not None:
        raise transient
    return ", ".join(str(outcome) for outcome in outcomes)


#: The platform operators' notice (``tenant.emails``).
PLATFORM_NOTICE_KEY = "platform.store_inbox_suppressed"


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def tell_platform_inbox_suppressed(address_hash: str) -> str:
    """Email the platform's operators that one of the store's inboxes (by
    its hash) is suppressed for every email (``emails.inboxes``), so they
    take it off the provider's list. Queued once per hold, when it is
    written (``inboxes.report_new_hold``). Returns each operator's outcome.

    Runs in the store's schema, where the holds are: they are read again
    (the address may have been removed meanwhile, or the store may have
    changed it, and nothing is sent), and the notice is built here, with
    every team that holds the address, since it is sent from ``public``.
    ``send_email`` tries every operator before it raises, so one
    operator's refused mailbox does not keep the notice from the next, and
    a transient failure is retried: a copy of the task (that retry, a
    message delivered twice) sends each operator one mail
    (``emails.log.delivering``), so it sends only to those not sent yet.
    """
    row = inboxes.oldest_hold(address_hash)
    if row is None:
        return "lifted"
    inbox = inboxes.inbox_of(row)
    tenant = bound_tenant()
    if inbox is None or tenant is None:
        return "not_an_inbox"
    notice = StoreInboxSuppressed(
        tenant=tenant,
        address_masked=row.recipient_masked,
        fields=inbox.fields,
        reason=row.reason,
        teams=tuple(
            EmailSuppression.objects.filter(
                address_hash=address_hash,
                scope=EmailSuppression.Scope.ALL,
            )
            .order_by("team")
            .values_list("team", flat=True)
            .distinct()
        ),
        since=row.created_at,
        hold_id=row.pk,
        store_api_url=get_tenant_api_base_url(),
    )
    return ", ".join(
        str(each.status)
        for each in email_send.send_email(PLATFORM_NOTICE_KEY, notice)
    )


#: An owner told within the interval, not sent the notice again.
TOLD_RECENTLY = "told_recently"


def _tell_each_owner(
    inbox: inboxes.SuppressedInbox,
) -> tuple[list[str], Exception | None]:
    """Each owner's outcome (a ``Status``, ``failed`` when it raised,
    :data:`TOLD_RECENTLY`) and the first transient failure, if any, for the
    task to retry. With no owner, one ``send_email`` call logs the
    ``skipped_no_recipient`` row."""
    recipients = inboxes.owners(inbox)
    if not recipients:
        return [
            each.status for each in email_send.send_email(SUPPRESSED_KEY, inbox)
        ], None
    key = inbox.suppression.address_hash
    told = inboxes.told_recently(key, timezone.now())
    outcomes: list[str] = []
    transient: Exception | None = None
    for recipient in recipients:
        owner = optout.address_hash(recipient.address)
        if owner in told:
            outcomes.append(TOLD_RECENTLY)
            continue
        try:
            [delivery] = email_send.send_email(
                SUPPRESSED_KEY, inbox, recipient=recipient
            )
        except Exception as error:
            # Logged and on the owner's EmailLog row by ``send_email``.
            outcomes.append(Status.FAILED)
            if is_sending_credentials_refused(error):
                continue
            if not is_permanent_failure(error):
                transient = transient or error
                continue
        else:
            outcomes.append(delivery.status)
        inboxes.mark_told(key, owner, timezone.now())
    return outcomes, transient
