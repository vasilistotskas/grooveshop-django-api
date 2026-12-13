from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from agent import outbox
from agent.actions import proposals
from agent.models import AgentChange, AgentOrderEvent, AgentOrderEventStatus
from core import celery_app, store_settings
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import TRANSIENT_DB_ERRORS

logger = logging.getLogger(__name__)


# Retries cover the database only. A failed delivery is not an error of
# the task: ``agent.outbox`` records it on the row and the sweep below
# attempts it again on the row's own schedule.
@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def deliver_agent_order_event(event_id: str) -> str:
    """The first attempt of an event, queued once its change committed."""
    return outbox.attempt(event_id)


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def deliver_due_agent_order_events() -> dict[str, int]:
    """Attempt this store's due events. Runs per tenant through
    ``tenant.tasks.fanout_deliver_due_agent_order_events``."""
    return outbox.deliver_due()


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def purge_expired_agent_order_events() -> dict[str, int]:
    """Delete delivered and failed events finished more than
    ``AGENT_ORDER_EVENT_RETENTION_DAYS`` ago. A pending event is kept.

    Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_agent_order_events``.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.AGENT_ORDER_EVENT_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        AgentOrderEvent.objects.filter(
            status__in=(
                AgentOrderEventStatus.DELIVERED,
                AgentOrderEventStatus.FAILED,
            ),
            finished_at__lt=cutoff,
        )
    )
    if deleted:
        logger.info("Purged %s agent order events", deleted)
    return {"deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def purge_expired_agent_changes() -> dict[str, int]:
    """Delete the records of AI-app changes older than the store's
    ``ADMIN_LOG_RETENTION_DAYS``: the same period as its admin history,
    of which they are the AI apps' part. ``0`` keeps every row.

    Runs per tenant through
    ``tenant.tasks.fanout_purge_expired_agent_changes``.
    """
    days = int(store_settings.store_setting("ADMIN_LOG_RETENTION_DAYS"))
    if days <= 0:
        return {"deleted": 0}
    cutoff = timezone.now() - timedelta(days=days)
    deleted = delete_in_batches(
        AgentChange.objects.filter(created_at__lt=cutoff)
    )
    if deleted:
        logger.info(
            "Purged %s AI app changes older than %s days", deleted, days
        )
    return {"deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def expire_agent_proposals() -> dict[str, int]:
    """Mark this store's waiting proposals past their time expired, so the
    list of AI changes shows what can still be confirmed. A proposal is
    refused after its time whether this has run or not
    (``agent.actions.proposals.apply``).

    Runs per tenant through ``tenant.tasks.fanout_expire_agent_proposals``.
    """
    expired = proposals.expire_due()
    if expired:
        logger.info("Expired %s AI app proposals", expired)
    return {"expired": expired}
