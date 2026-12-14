"""The emails of a withdrawal statement (``order.withdrawals``).

Each is queued once per statement, after its commit. ``emails.log`` keys a
delivery on the task id, so a redelivered or retried task mails once.
"""

import logging

from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import MAIL_TRANSIENT_ERRORS
from emails import send as email_send
from order.models import OrderWithdrawal

logger = logging.getLogger(__name__)


def _send(type_key: str, withdrawal_id: int) -> bool:
    withdrawal = (
        OrderWithdrawal.objects.select_related("order__user")
        .filter(pk=withdrawal_id)
        .first()
    )
    if withdrawal is None:
        logger.error(
            "Could not send %s: withdrawal %s not found",
            type_key,
            withdrawal_id,
            extra={"withdrawal_id": withdrawal_id},
        )
        return False
    deliveries = email_send.send_email(type_key, withdrawal)
    if not email_send.was_sent(deliveries):
        logger.warning(
            "%s for withdrawal %s not sent (%s)",
            type_key,
            withdrawal_id,
            deliveries[0].status,
            extra={"withdrawal_id": withdrawal_id},
        )
        return False
    return True


@celery_app.task(
    name="order.tasks.send_withdrawal_received_email",
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_withdrawal_received_email(self, withdrawal_id: int) -> bool:
    """The acknowledgement the law requires, to the customer: the statement
    and when it was sent, on a durable medium."""
    return _send("order.withdrawal_received", withdrawal_id)


@celery_app.task(
    name="order.tasks.send_withdrawal_alert_email",
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_withdrawal_alert_email(self, withdrawal_id: int) -> bool:
    """Tell the store's staff a statement arrived."""
    return _send("team.withdrawal_received", withdrawal_id)
