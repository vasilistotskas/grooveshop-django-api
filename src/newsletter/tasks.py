"""The sender's runs, the sweep that keeps them going, the notice of a paused
campaign and the retention of its recipients."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_DB_ERRORS,
    TRANSIENT_ERRORS,
)
from core.store_settings import store_setting
from emails import send as email_send
from newsletter import delivery, sending
from newsletter.emails import NOT_STARTED_KEY, PAUSED_KEY
from newsletter.models import CampaignRecipient, NewsletterCampaign
from newsletter.report import counts_of
from tenant.celery import TenantTask, run_for_all_tenants

logger = logging.getLogger(__name__)

Status = NewsletterCampaign.Status

#: A run this late was lost: the message that was to start it, or its worker.
LOST_AFTER = timedelta(minutes=1)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=5,
    retry_jitter=True,
)
def send_campaign_batch(campaign_id: int, step: int) -> str:
    """Send one batch of a campaign: its run number *step*
    (``newsletter.delivery.run``), which queues the next.

    Running it again is safe: a run that ended has moved the step, and one
    that died left its batch to be sent again under the same key.
    """
    return delivery.run(campaign_id, step)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=5,
    retry_jitter=True,
)
def start_scheduled_campaign(campaign_id: int) -> str:
    """Start a scheduled campaign at its time, or put it back to draft and
    tell the store (``newsletter.sending.start_scheduled``). The sweep queues
    it again each minute until it did one of the two."""
    return sending.start_scheduled(campaign_id)


@celery_app.task(
    base=MonitoredTask,
    max_retries=0,
)
def queue_due_campaigns() -> int:
    """Queue the run of each campaign whose time has come and that nothing
    else started: one that waited for the next day or for a fault to pass, and
    one whose message or worker was lost. And the start of each scheduled one
    whose time has come, the earliest first. Returns how many."""
    now = timezone.now()
    scheduled = list(
        NewsletterCampaign.objects.filter(
            status=Status.SCHEDULED, scheduled_for__lte=now
        )
        .order_by("scheduled_for", "pk")
        .values_list("pk", flat=True)
    )
    for campaign_id in scheduled:
        start_scheduled_campaign.delay(campaign_id)
    due = NewsletterCampaign.objects.filter(
        status__in=(Status.SENDING, Status.CANCELLED),
        finished_at__isnull=True,
        next_batch_at__lte=now - LOST_AFTER,
    ).values_list("pk", "step")
    for campaign_id, step in due:
        send_campaign_batch.delay(campaign_id, step)
    return len(due) + len(scheduled)


# Suspended stores too: a run there sends nothing, it pauses the campaign, so
# that it does not go on by itself when the store is back.
@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_queue_due_campaigns"
)
def fanout_queue_due_campaigns():
    return run_for_all_tenants(
        "newsletter.tasks.queue_due_campaigns", include_suspended=True
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def tell_campaign_paused(campaign_id: int, step: int) -> str:
    """Tell the store that something paused its campaign at run *step*. Read
    again first: somebody may have pressed Cancel since, or Continue, which
    moves the step, also when it was paused again after that."""
    campaign = NewsletterCampaign.objects.filter(
        pk=campaign_id, status=Status.PAUSED, step=step
    ).first()
    if campaign is None:
        return "no longer paused"
    return ", ".join(
        str(each.status) for each in email_send.send_email(PAUSED_KEY, campaign)
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def tell_campaign_not_started(campaign_id: int) -> str:
    """Tell the store that a scheduled campaign is a draft again. Read again
    first: somebody may have sent, scheduled or edited it since."""
    campaign = (
        NewsletterCampaign.objects.filter(pk=campaign_id, status=Status.DRAFT)
        .exclude(not_started_reason="")
        .first()
    )
    if campaign is None:
        return "no longer waiting for the store"
    return ", ".join(
        str(each.status)
        for each in email_send.send_email(NOT_STARTED_KEY, campaign)
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_campaign_recipients() -> dict[str, int]:
    """Delete the recipients of the campaigns that ended more than
    ``EMAIL_LOG_RETENTION_DAYS`` ago; ``0`` keeps them.

    Their numbers are written on the campaign first (``totals``), once: a
    sweep that stopped half way counted them all before it deleted any.
    """
    days = int(store_setting("EMAIL_LOG_RETENTION_DAYS"))
    if days <= 0:
        return {"deleted": 0}
    deleted = 0
    ended = NewsletterCampaign.objects.filter(
        finished_at__lt=timezone.now() - timedelta(days=days)
    )
    for campaign_id in list(
        ended.filter(recipients__isnull=False)
        .distinct()
        .values_list("pk", flat=True)
    ):
        _write_totals(campaign_id)
        deleted += delete_in_batches(
            CampaignRecipient.objects.filter(campaign_id=campaign_id)
        )
    if deleted:
        logger.info(
            "Purged %s campaign recipients older than %s days", deleted, days
        )
    return {"deleted": deleted}


@transaction.atomic
def _write_totals(campaign_id: int) -> None:
    campaign = NewsletterCampaign.objects.select_for_update(no_key=True).get(
        pk=campaign_id
    )
    if campaign.totals:
        return
    NewsletterCampaign.objects.filter(pk=campaign_id).update(
        totals=counts_of(campaign)
    )


# Who a store wrote to is personal data, so the sweep reaches SUSPENDED
# stores too, as the email log's does.
@celery_app.task(
    base=TenantTask,
    name="tenant.tasks.fanout_purge_expired_campaign_recipients",
)
def fanout_purge_expired_campaign_recipients():
    return run_for_all_tenants(
        "newsletter.tasks.purge_expired_campaign_recipients",
        include_suspended=True,
    )
