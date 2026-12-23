import logging

from django.contrib.auth import get_user_model

from blog import youtube
from blog.emails import PendingComment
from blog.models.comment import BlogComment
from core import celery_app
from core.monitored_task import MonitoredTask
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_ERRORS,
    TRANSIENT_HTTP_ERRORS,
)
from emails import send as email_send
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationTypeEnum,
)
from notification.services import create_user_notification
from tenant.celery import TenantTask, run_for_all_tenants

logger = logging.getLogger(__name__)

User = get_user_model()


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=(*TRANSIENT_ERRORS, *TRANSIENT_HTTP_ERRORS),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=900,
    retry_jitter=True,
)
def fetch_new_youtube_videos(video_ids: list[str]) -> None:
    """Fetch what YouTube says about the videos of a post just saved, those
    the store does not know yet (``blog.youtube``)."""
    youtube.fetch_unknown(video_ids)


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=(*TRANSIENT_ERRORS, *TRANSIENT_HTTP_ERRORS),
    max_retries=3,
    retry_backoff=60,
    retry_backoff_max=900,
    retry_jitter=True,
)
def refresh_youtube_videos() -> None:
    """Read the details of every video the store's posts embed again, and
    drop those no post embeds any more (``blog.youtube``)."""
    youtube.refresh_all()


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    max_retries=3,
    retry_backoff=True,
)
def purge_expired_youtube_videos() -> dict[str, int]:
    """Delete the video details that could not be refreshed within
    ``YOUTUBE_DETAILS_MAX_AGE_DAYS`` (``blog.youtube``)."""
    return {"deleted": youtube.purge_expired()}


@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_refresh_youtube_videos"
)
def fanout_refresh_youtube_videos():
    return run_for_all_tenants("blog.tasks.refresh_youtube_videos")


@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_purge_expired_youtube_videos"
)
def fanout_purge_expired_youtube_videos():
    return run_for_all_tenants(
        "blog.tasks.purge_expired_youtube_videos", include_suspended=True
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_comment_pending_alert(comment_id: int, post_title: str) -> dict:
    """Email the store's operators that a blog comment waits for approval.

    One mail per entry into waiting (see ``BlogCommentWriteSerializer.save``),
    as the ``ops.comment_pending`` email type, so the store's switch and
    recipients apply. A comment approved before this ran, or whose post was
    deleted, is skipped: there is nothing left to approve. ``post_title`` is
    the subject's input, fixed when the alert was queued, so a retry is the
    same delivery and no inbox gets it twice.
    """
    comment = (
        BlogComment.objects.with_translations()
        .with_user()
        .filter(pk=comment_id, approved=False, post__isnull=False)
        .first()
    )
    if comment is None:
        return {"status": "skipped", "reason": "not_waiting"}

    sent = email_send.was_sent(
        email_send.send_email(
            "ops.comment_pending", PendingComment(comment, post_title)
        )
    )
    return {"status": "sent" if sent else "skipped", "comment_id": comment.pk}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="notify_comment_liked",
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def notify_comment_liked_task(
    self,
    comment_id: int,
    liker_user_ids: list[int],
    blog_post_url: str,
    comment_owner_id: int,
) -> None:
    """Create in-app notifications for users who liked a blog comment.

    Runs in a Celery worker to avoid async_to_sync deadlocks under ASGI
    (Uvicorn). Called from the m2m_changed signal in blog.signals.
    """
    try:
        comment_owner = User.objects.get(id=comment_owner_id)
    except User.DoesNotExist:
        logger.error(
            "notify_comment_liked_task: comment owner %s not found",
            comment_owner_id,
        )
        return

    for user_id in liker_user_ids:
        if user_id == comment_owner_id:
            continue

        try:
            liker = User.objects.get(id=user_id)
        except User.DoesNotExist:
            logger.error(
                "notify_comment_liked_task: liker %s not found", user_id
            )
            continue

        liker_label = liker.username or liker.email
        create_user_notification(
            comment_owner,
            kind=NotificationKindEnum.INFO,
            category=NotificationCategoryEnum.REVIEW,
            notification_type=NotificationTypeEnum.COMMENT_LIKED,
            link=blog_post_url,
            distinct_by=user_id,
            # Plain text — the ``link`` carries the blog-post URL and
            # the UI treats the notification card as a single tap
            # target, so ``<a>`` tags in the copy would render as
            # literal HTML.
            translations={
                "en": {
                    "title": "Your comment was liked",
                    "message": (
                        f"{liker_label} liked your comment. "
                        f"Tap to see the thread."
                    ),
                },
                "el": {
                    "title": "Το σχόλιό σου πήρε like!",
                    "message": (
                        f"Στον χρήστη {liker_label} άρεσε το σχόλιό σου. "
                        f"Πάτα εδώ για να δεις τη συζήτηση."
                    ),
                },
            },
        )
