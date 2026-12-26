"""Celery tasks for the answers to a store's forms."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import MAIL_TRANSIENT_ERRORS, TRANSIENT_DB_ERRORS
from core.store_settings import store_setting
from emails import send as email_send
from forms.models import FormAnswer
from tenant.celery import TenantTask, run_for_all_tenants
lazy from forms.emails import FormAnswerNotice, FormAnswersPlace

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_form_answer_email(answer_id: int, is_last: bool) -> bool:
    """Tell the store that someone sent one of its forms
    (``team.form_answer``). *is_last*: the next answers of the hour are not
    mailed. False when the answer is deleted by then, or nothing was sent (the
    store has no address, or switched the email off)."""
    answer = FormAnswer.objects.filter(pk=answer_id).first()
    if answer is None:
        return False
    return email_send.was_sent(
        email_send.send_email(
            "team.form_answer", FormAnswerNotice(answer, is_last)
        )
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_form_answers_place(level: str, kept: int) -> bool:
    """Tell the store that it keeps *kept* answers: soon it can take no more,
    or it takes none now (``team.form_answers_nearly_full``, ``_full``)."""
    return email_send.was_sent(
        email_send.send_email(
            f"team.form_answers_{level}", FormAnswersPlace(kept)
        )
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
)
def purge_expired_form_answers() -> int:
    """Delete the answers older than the store's ``FORM_ANSWERS_RETENTION_DAYS``,
    handled or not; ``0`` keeps them. Suspected spam that nobody handled goes
    after ``FORM_ANSWERS_SPAM_RETENTION_DAYS`` in any store, so its place
    (``forms.answering``) empties by itself."""
    now = timezone.now()
    stale = Q(
        suspected_spam=True,
        handled_at__isnull=True,
        created_at__lt=now
        - timedelta(days=settings.FORM_ANSWERS_SPAM_RETENTION_DAYS),
    )
    days = int(store_setting("FORM_ANSWERS_RETENTION_DAYS"))
    if days > 0:
        stale |= Q(created_at__lt=now - timedelta(days=days))
    deleted = delete_in_batches(FormAnswer.objects.filter(stale))
    if deleted:
        logger.info(
            "Purged %s form answers (the store keeps them %s days)",
            deleted,
            days,
        )
    return deleted


# Personal data the platform promised to delete, so it reaches SUSPENDED
# stores too.
@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_purge_expired_form_answers"
)
def fanout_purge_expired_form_answers():
    return run_for_all_tenants(
        "forms.tasks.purge_expired_form_answers", include_suspended=True
    )
