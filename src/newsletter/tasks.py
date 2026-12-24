"""The retention sweep of a campaign's recipients."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import TRANSIENT_DB_ERRORS
from core.store_settings import store_setting
from newsletter.models import CampaignRecipient, NewsletterCampaign
from tenant.celery import TenantTask, run_for_all_tenants

logger = logging.getLogger(__name__)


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
