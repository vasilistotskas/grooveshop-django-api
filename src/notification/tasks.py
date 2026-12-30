import logging
from datetime import timedelta

import requests
from channels.layers import get_channel_layer
from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from core import celery_app, retention, retry
from core.api.tokens import live_sessions
from core.monitored_task import MonitoredTask
from core.retry import TRANSIENT_ERRORS
from notification import web_push
from notification.groups import send_to_user_group
from notification.models.push import PushSubscription
from notification.models.user import NotificationUser

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="Send Notification Task",
    max_retries=3,
    # ``send_to_user_group`` raises the builtin ``TimeoutError`` at its
    # deadline, which ``TRANSIENT_ERRORS`` already retries.
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    soft_time_limit=settings.NOTIFICATION_TASK_SOFT_TIME_LIMIT,
    time_limit=settings.NOTIFICATION_TASK_TIME_LIMIT,
)
def send_notification_task(self, data: dict, *args, **kwargs):
    """Push one ``NotificationUser`` to its user's sockets, once.

    The storefront shows a toast for every frame, and a copy of this task
    (a retry, a message delivered again, the sweep's copy of a publish)
    would push the same row again. So the push first claims the row
    (``pushed_at``, a compare-and-set): a copy that finds it claimed pushes
    nothing. A push that fails gives the claim back for the retry. A worker
    that dies between the claim and the push loses that toast; the
    notification itself stays in the user's list.
    """
    user_id = data.get("user_id")
    row_id = data.get("id")
    if not user_id or not row_id:
        logger.error("send_notification_task called without user_id or id")
        return

    channel_layer = get_channel_layer()
    if not channel_layer:
        logger.error("send_notification_task: channel layer is not configured")
        return

    unpushed = NotificationUser.objects.filter(
        pk=row_id, pushed_at__isnull=True
    )
    if not unpushed.update(pushed_at=timezone.now()):
        if NotificationUser.objects.filter(pk=row_id).exists():
            logger.info(
                "send_notification_task: notification %s was already pushed",
                row_id,
            )
        else:
            # Removed by its user since, or looked for in the wrong store's
            # schema: the second would be a routing bug.
            logger.warning(
                "send_notification_task: notification %s is gone", row_id
            )
        return

    # The group is named after the schema active on this worker
    # connection.  The task is dispatched via TenantTask (or MonitoredTask
    # with a _schema_name header) so connection.schema_name is set
    # correctly by the time we run.
    try:
        send_to_user_group(
            channel_layer,
            user_id,
            {
                "type": "send_notification",
                "user": user_id,
                "id": row_id,
                "seen": data.get("seen", False),
                "link": data.get("link", ""),
                "kind": data.get("kind", ""),
                "category": data.get("category", ""),
                "priority": data.get("priority", ""),
                "notification_type": data.get("notification_type", ""),
                "translations": data.get("translations", {}),
            },
        )
    except BaseException:
        NotificationUser.objects.filter(pk=row_id).update(pushed_at=None)
        raise


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=(*retry.TRANSIENT_ERRORS, *retry.TRANSIENT_HTTP_ERRORS),
    retry_backoff=web_push.RETRY_DELAY_SECONDS,
    # Jitter would draw each wait from zero up.
    retry_jitter=False,
    soft_time_limit=settings.PUSH_TASK_SOFT_TIME_LIMIT,
    time_limit=settings.PUSH_TASK_TIME_LIMIT,
)
def send_web_push(self, recipient_uuid: str, device_id: int):
    """A redelivery can send twice. The notification id is the tag, so
    the browser replaces the first notice instead of stacking a copy."""
    again = web_push.deliver(
        recipient_uuid, device_id, attempt=self.request.retries
    )
    if again is not None:
        status, wait = again
        # ``exc`` is what a last attempt raises.
        raise self.retry(
            countdown=wait,
            exc=requests.HTTPError(f"Push service status {status}"),
        )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=retry.TRANSIENT_DB_ERRORS,
    retry_backoff=True,
)
def purge_stale_push_subscriptions() -> int:
    """Delete the devices whose login has ended without anything saying so (a
    session that expired), and those unused for the retention period, which a
    new subscription or a successful delivery restarts."""
    before = timezone.now() - timedelta(
        days=settings.PUSH_SUBSCRIPTION_RETENTION_DAYS
    )
    unused = (
        Q(last_delivered__isnull=True) | Q(last_delivered__lt=before)
    ) & Q(subscribed__lt=before)
    login_ended = ~Exists(
        live_sessions().filter(session_key=OuterRef("session_key"))
    )
    return retention.delete_in_batches(
        PushSubscription.objects.filter(unused | login_ended)
    )
