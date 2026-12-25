"""The sender's runs, the sweep that keeps them going, the notice of a paused
campaign and the retention of its recipients."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Count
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
from newsletter import delivery
from newsletter.emails import PAUSED_KEY
from newsletter.models import CampaignRecipient, NewsletterCampaign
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
    max_retries=0,
)
def queue_due_campaigns() -> int:
    """Queue the run of each campaign whose time has come and that nothing
    else started: one that waited for the next day or for a fault to pass, and
    one whose message or worker was lost. Returns how many."""
    now = timezone.now()
    due = NewsletterCampaign.objects.filter(
        status__in=(Status.SENDING, Status.CANCELLED),
        finished_at__isnull=True,
        next_batch_at__lte=now - LOST_AFTER,
    ).values_list("pk", "step")
    for campaign_id, step in due:
        send_campaign_batch.delay(campaign_id, step)
    return len(due)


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
    totals: dict[str, int] = {}
    for status, reason, count in (
        campaign.recipients.values_list("status", "skip_reason")
        .annotate(count=Count("pk"))
        .order_by("status", "skip_reason")
    ):
        totals[f"{status}:{reason}" if reason else status] = count
    NewsletterCampaign.objects.filter(pk=campaign_id).update(totals=totals)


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
