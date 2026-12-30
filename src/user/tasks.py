import json
import logging
from datetime import datetime, timedelta
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core import celery_app
from core.cache.edge import EdgePurgeError
from core.monitored_task import MonitoredTask
from core.net.safe_fetch import FetchError, safe_fetch
from core.retry import (
    MAIL_TRANSIENT_ERRORS,
    TRANSIENT_ERRORS,
    TRANSIENT_HTTP_ERRORS,
    is_recipient_refused,
)
from core.store_settings import store_setting
from core.uploads import image_limits, prepare_servable_image
from emails.customers import accounts_that_bought
from emails.send import Status, send_email, was_sent
from notification.groups import send_to_user_group
from order import privacy as order_privacy
from tenant import celery as tenant_celery
from user.emails import AllauthMail
from user.models.account import UserAccount
from user.models.data_export import UserDataExport
from user.models.subscription import SubscriptionTopic, UserSubscription
from user.services import gdpr, photo_removal, subscription_mail
from user.services.subscription import (
    NewsletterFormOutcome,
    dispatch_already_subscribed_notice,
    dispatch_confirmation,
    lock_account,
    subscribe_email_to_newsletter,
)

User = get_user_model()

logger = logging.getLogger(__name__)

# ``send_inactive_user_notifications`` stops once MORE than this many
# sends have failed in one run: that many failures points at the mail
# backend, not at individual users, and the next run resumes anyway.
_MAX_REENGAGEMENT_FAILURES = 50

# The first wait, doubled at each retry, of a purge that failed. Cloudflare's
# Free plan takes 5 purges a minute for all stores together, after a burst of
# 25, and the stores' daily runs come due at one time: retries a few seconds
# apart would all meet the same limit.
_PHOTO_PURGE_BACKOFF_SECONDS = 60


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="Download Social Avatar",
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def download_social_avatar_task(self, user_id: int, picture_url: str):
    """Download a social provider avatar and save it to the user's image field."""

    if not User.objects.filter(pk=user_id).exists():
        logger.error("User %s not found for avatar download", user_id)
        return

    try:
        fetched = safe_fetch(
            picture_url, max_bytes=image_limits().largest_file_bytes
        )
    except FetchError as e:
        logger.error("Failed to retrieve image from %s: %s", picture_url, e)
        raise

    # The same rule as every other image path: the format and pixel
    # caps, and no GPS position in what is stored. A provider's file that
    # fails it is dropped, and nothing about it will change on a retry.
    upload = SimpleUploadedFile(
        "avatar", fetched.content, content_type=fetched.content_type
    )
    try:
        upload, source = prepare_servable_image(upload, allow_svg=False)
    except ValidationError as e:
        logger.warning(
            "Avatar from %s refused for user %s: %s",
            picture_url,
            user_id,
            "; ".join(e.messages),
        )
        return

    extension = "jpg" if source.format == "jpeg" else source.format
    with transaction.atomic():
        # Under the account's lock, which erasure takes too, and on a row
        # read after it: the download takes seconds, and saving an account
        # erased meanwhile would insert it again, with its photo.
        if not lock_account(user_id):
            return
        User.objects.get(pk=user_id).image.save(f"avatar.{extension}", upload)


@celery_app.task(
    base=MonitoredTask, bind=True, max_retries=3, default_retry_delay=300
)
def send_subscription_confirmation_email_task(
    self, subscription_id: int
) -> bool:
    """Send the confirmation email for a pending subscription.

    Retries 3 times, 300 s apart (``default_retry_delay``), when sending
    fails — ``send_subscription_confirmation`` lets the mail error
    through for exactly that. Safe to run multiple times — the helper is
    a no-op once the subscription is no longer PENDING. Serves account
    and guest (newsletter form) rows alike.
    """
    try:
        subscription = UserSubscription.objects.select_related(
            "user", "topic"
        ).get(id=subscription_id)
    except UserSubscription.DoesNotExist:
        logger.error(
            "Subscription %s not found for confirmation email", subscription_id
        )
        return False

    try:
        return subscription_mail.send_subscription_confirmation(subscription)
    except Exception as exc:
        if is_recipient_refused(exc):
            # Not a failure to retry: the mail server says nobody can
            # read this address.
            logger.warning(
                "Confirmation for subscription %s refused by the mail "
                "server: %s",
                subscription_id,
                exc,
            )
            subscription.mark_bounced()
            return False
        logger.error(
            "Error sending subscription confirmation for %s: %s",
            subscription_id,
            exc,
        )
        if self.request.retries < self.max_retries:
            raise self.retry(exc=exc) from exc
        return False


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    # The submitted address and the visitor's network identity are the
    # payload; keep them out of the failure log.
    sensitive_kwargs=frozenset({"email", "consent_ip", "consent_user_agent"}),
)
def subscribe_to_newsletter_task(
    self,
    *,
    topic_id: int,
    email: str,
    consent_text: str,
    consent_ip: str | None,
    consent_user_agent: str,
    language: str,
    consented_at: str,
) -> dict:
    """Everything the newsletter form does that depends on the address.

    ``NewsletterSubscribeView`` only validates the request and snapshots
    the consent, then always enqueues this one task and answers 202 — so
    the request's cost cannot tell a new address from a confirmed one.
    Here: the row lookup, the verified-owner attach, (re-)arming with the
    cooldown, the insert race, and queuing the email that answers the
    submission: the confirmation link, or, for an address that is already
    confirmed, the notice that says so (each carries its own retry
    policy). Runs in the requesting tenant's schema
    (``dispatch_on_commit`` pins it; ``TenantTask`` enters it).
    """
    topic = SubscriptionTopic.objects.newsletters().filter(pk=topic_id).first()
    if topic is None:
        # The topic stopped being a newsletter on offer between request and
        # run. Being the default is not asked again: the visitor agreed to
        # this one.
        logger.info(
            "subscribe_to_newsletter_task: topic %s is no longer a "
            "newsletter on offer",
            topic_id,
        )
        return {"status": "skipped", "reason": "topic_unavailable"}

    result = subscribe_email_to_newsletter(
        topic=topic,
        email=email,
        consent_text=consent_text,
        consent_ip=consent_ip,
        consent_user_agent=consent_user_agent,
        language=language,
        consented_at=datetime.fromisoformat(consented_at),
    )
    if result is None:
        return {"status": "noop"}
    match result.outcome:
        case NewsletterFormOutcome.ARMED:
            dispatch_confirmation(result.subscription)
            return {
                "status": "armed",
                "subscription_id": result.subscription.id,
            }
        case NewsletterFormOutcome.ALREADY_SUBSCRIBED:
            dispatch_already_subscribed_notice(result.subscription)
            return {
                "status": "already_subscribed",
                "subscription_id": result.subscription.id,
            }


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def send_newsletter_already_subscribed_email_task(
    self, subscription_id: int
) -> bool:
    """Tell the owner of a confirmed subscription that it already exists.

    Serves account and guest (newsletter form) rows alike. The cooldown
    was claimed when the task was queued, so a retry re-sends the same
    notice and nothing else. A permanent refusal of every recipient (the
    address cannot receive mail) marks the row BOUNCED, as for the
    confirmation: nothing more is written to it, and a new submission
    starts over with a fresh confirmation link.
    """
    try:
        subscription = UserSubscription.objects.select_related(
            "user", "topic"
        ).get(id=subscription_id)
    except UserSubscription.DoesNotExist:
        logger.error(
            "Subscription %s not found for the already-subscribed notice",
            subscription_id,
        )
        return False
    try:
        return subscription_mail.send_already_subscribed_notice(subscription)
    except Exception as exc:
        if not is_recipient_refused(exc):
            raise
        logger.warning(
            "Already-subscribed notice for subscription %s refused by the "
            "mail server: %s",
            subscription_id,
            exc,
        )
        subscription.mark_bounced()
        return False


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="export_user_data",
    max_retries=3,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def export_user_data_task(self, export_id: int) -> dict:
    """Compile the user's data, write JSON to private media, email them.

    Idempotent: a bundle is written once, and a run that finds it READY (the
    email's own retry, a redelivery) only emails them. The row decides whether there is work, when the task
    starts (``gdpr.claim_export``) and again before the file is written
    (``gdpr.store_export``).

    The bundle goes under ``PRIVATE_MEDIA_ROOT/_gdpr_exports/``: the
    ``mediafiles_private`` volume is the only writable path mounted into both
    the backend and the celery_worker pods. Nothing serves these files but
    their owner's download, ``UserAccountViewSet.download_data_export``.
    """
    export = gdpr.claim_export(export_id, retrying=self.request.retries > 0)
    if export is not None and not export.is_ready:
        try:
            payload = gdpr.compile_user_data(export.user)
            export = gdpr.store_export(
                export_id,
                json.dumps(payload, ensure_ascii=False, indent=2).encode(
                    "utf-8"
                ),
            )
        except Exception as exc:
            gdpr.fail_export(export_id, str(exc)[:2000])
            logger.exception(
                "export_user_data_task: failed for export %s", export_id
            )
            raise
    if export is None:
        logger.info("export_user_data_task: export %s has no work", export_id)
        return {"status": "skipped", "reason": "export_not_wanted"}

    # The bundle stays READY whatever becomes of the email: the customer finds
    # it in their account, and a retry only sends the email again.
    if not was_sent(send_email("user.data_export_ready", export)):
        logger.warning(
            "export_user_data_task: export %s ready but the email was not sent",
            export_id,
        )

    logger.info(
        "export_user_data_task: export %s ready (%s bytes) for user %s",
        export_id,
        export.file_size,
        export.user_id,
    )
    return {
        "status": "success",
        "export_id": export_id,
        "size_bytes": export.file_size,
    }


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="push_force_logout",
    max_retries=3,
    # ``send_to_user_group`` raises the builtin ``TimeoutError`` at its
    # deadline, which ``TRANSIENT_ERRORS`` already retries.
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    soft_time_limit=settings.NOTIFICATION_TASK_SOFT_TIME_LIMIT,
    time_limit=settings.NOTIFICATION_TASK_TIME_LIMIT,
)
def push_force_logout(
    self,
    user_id: int,
    revoked_at: float,
    kept_login: str | None = None,
    renewed_login: str | None = None,
) -> None:
    """Tell the user's open sockets that their tokens were revoked.

    Queued after a password change, a password reset, an email change or
    an account deletion, which revoke the tokens themselves before this
    runs: the push only closes the tabs sooner, so it never decides the
    request's answer (#673). ``revoked_at`` (a Unix timestamp taken when
    the tokens were revoked) lets a socket opened by a later sign-in keep
    running when this push arrives after it.

    ``kept_login`` is the login that made the change and goes on, named by
    the digest of the API token it had, and ``renewed_login`` that of the
    token it has now (``user.services.logins``); none for a change that ends
    every login.
    """
    layer = get_channel_layer()
    if layer:
        send_to_user_group(
            layer,
            user_id,
            {
                "type": "force.logout",
                "revoked_at": revoked_at,
                "kept_login": kept_login,
                "renewed_login": renewed_login,
            },
        )


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="push_login_ended",
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    soft_time_limit=settings.NOTIFICATION_TASK_SOFT_TIME_LIMIT,
    time_limit=settings.NOTIFICATION_TASK_TIME_LIMIT,
)
def push_login_ended(self, user_id: int, ended_logins: list[str]) -> None:
    """Close the user's open sockets of the logins that ended, and no other.

    Queued by ``user.services.logins.end_api_access``. ``ended_logins`` are
    the digests of their API tokens, which a socket knows its login by.
    """
    layer = get_channel_layer()
    if layer:
        send_to_user_group(
            layer, user_id, {"type": "login.ended", "logins": ended_logins}
        )


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    name="delete_user_account",
    max_retries=2,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def delete_user_account_task(self, user_id: int) -> dict:
    """Async right-to-erasure.

    The viewset does the password re-auth synchronously (so a failure
    surfaces as a 401 to the user) and then hands off to this task for
    the actual scrub, which can take seconds on accounts with lots of
    orders.
    """

    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        logger.info(
            "delete_user_account_task: user %s already gone — nothing to do",
            user_id,
        )
        return {"status": "noop", "reason": "already_deleted"}

    counts = gdpr.anonymise_and_delete_user(user)
    return {"status": "success", "counts": counts}


@celery_app.task(
    base=MonitoredTask, bind=True, max_retries=3, default_retry_delay=300
)
def cleanup_expired_data_exports(self) -> dict:
    """Delete the PII bundle files of expired GDPR exports, mark them EXPIRED,
    and fail stuck unfinished exports.

    Right-of-access exports are written to the private media PVC and are only
    valid for ``EXPORT_TTL``. Without this cleanup the exported personal data
    lingered on disk indefinitely past its expiry (G0435), and an unfinished
    export whose worker died stayed ``PENDING``/``PROCESSING`` with no
    ``expires_at`` for ever. Registered as a periodic beat task.
    """
    now = timezone.now()

    stale = UserDataExport.objects.filter(expires_at__lt=now).exclude(
        status=UserDataExport.Status.EXPIRED
    )

    expired = 0
    stranded = 0
    for export in stale:
        if export.file_path:
            try:
                gdpr.remove_bundle(export.file_path)
            except OSError:
                # Clearing file_path here would be the last reference to
                # a bundle holding the subject's complete personal data,
                # past its TTL, with nothing left that could ever find
                # it again. Leave the row pending so the next run
                # retries, and log at ERROR: an undeleted export past
                # expiry is a retention breach, not a warning.
                logger.exception(
                    "cleanup_expired_data_exports: could not remove %s for "
                    "export %s — the bundle is still on disk past its "
                    "expiry; leaving the row pending for the next run",
                    export.file_path,
                    export.pk,
                )
                stranded += 1
                continue

        export.status = UserDataExport.Status.EXPIRED
        export.file_path = ""
        export.file_size = 0
        export.save(
            update_fields=[
                "status",
                "file_path",
                "file_size",
                "updated_at",
            ]
        )
        expired += 1

    failed, stuck_stranded = gdpr.fail_stuck_exports(gdpr.stuck_before())
    stranded += stuck_stranded

    logger.info(
        "cleanup_expired_data_exports: expired %s export(s), failed %s "
        "stuck export(s), %s stranded",
        expired,
        failed,
        stranded,
    )
    return {
        "status": "success",
        "expired": expired,
        "failed": failed,
        "stranded": stranded,
    }


#: A guest newsletter signup that was never confirmed within this window
#: is deleted: the address and its consent record were given for a
#: subscription that never came into being.
UNCONFIRMED_GUEST_SUBSCRIPTION_RETENTION_DAYS = 30


@celery_app.task(
    base=MonitoredTask, bind=True, max_retries=3, default_retry_delay=300
)
def purge_unconfirmed_guest_subscriptions(self) -> dict:
    """Delete guest subscriptions still PENDING 30 days after their last
    confirmation email. Registered as a periodic beat task (fanned out
    per tenant). Account rows are never touched: they are the account's
    own preferences, and erasure of those goes through the account.
    """

    cutoff = timezone.now() - timedelta(
        days=UNCONFIRMED_GUEST_SUBSCRIPTION_RETENTION_DAYS
    )
    deleted, _ = UserSubscription.objects.filter(
        user__isnull=True,
        status=UserSubscription.SubscriptionStatus.PENDING,
        confirmation_sent_at__lt=cutoff,
    ).delete()
    logger.info(
        "purge_unconfirmed_guest_subscriptions: deleted %s row(s)", deleted
    )
    return {"status": "success", "deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=(*TRANSIENT_ERRORS, *TRANSIENT_HTTP_ERRORS, EdgePurgeError),
    retry_backoff=_PHOTO_PURGE_BACKOFF_SECONDS,
    retry_jitter=True,
)
def remove_profile_photos() -> dict:
    """Remove the recorded profile photos of the active schema
    (``user.services.photo_removal``). Queued when an account is deleted, and
    a daily beat task for the replaced ones and for what an earlier run could
    not finish."""
    counts = remove_recorded_photos()
    logger.info("remove_profile_photos: %s", counts)
    return {"status": "success", **counts}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=(*TRANSIENT_ERRORS, *TRANSIENT_HTTP_ERRORS, EdgePurgeError),
    retry_backoff=_PHOTO_PURGE_BACKOFF_SECONDS,
    retry_jitter=True,
)
def purge_profile_photo_images() -> dict:
    """The second step alone, for the photos whose time has come. Queued by
    the run that found some waiting; it queues nothing itself, so one run is
    followed by one purge, however many photos are removed meanwhile."""
    counts = photo_removal.purge_images()
    logger.info("purge_profile_photo_images: %s", counts)
    return {"status": "success", **counts}


def remove_recorded_photos() -> dict[str, int]:
    """Both steps of a removal, as far as their time has come.

    The purge of what has to wait is queued by what the records say, not by
    what this run did: one that failed half way leaves records that its retry
    finds waiting. A file that cannot be removed does not hold back the photos
    whose time has come.
    """
    try:
        files = photo_removal.remove_files()
    finally:
        if photo_removal.images_wait():
            tenant_celery.dispatch_on_commit(
                purge_profile_photo_images,
                countdown=photo_removal.PURGE_RUN_DELAY.total_seconds(),
            )
        images = photo_removal.purge_images()
    return {
        "removed": images["removed"],
        "waiting": files["waiting"],
        "kept": files["kept"] + images["kept"],
    }


@celery_app.task(base=MonitoredTask)
def erase_late_carrier_data() -> dict:
    """Clear the carrier data that reached an erased order after its
    erasure (``order.privacy.erase_late_carrier_data``): a parcel still
    moving goes on being tracked, delivered and paid out. Registered as a
    periodic beat task, fanned out per tenant."""
    counts = order_privacy.erase_late_carrier_data()
    logger.info("erase_late_carrier_data: %s", counts)
    return {"status": "success", **counts}


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    # The class decides what MAY retry; ``MonitoredTask.retry`` then
    # stops on a 5xx reply code (``core.retry.is_permanent_failure``).
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=5,
    # A password reset link, a login code and a verification code are the
    # secret: keep the context out of ``MonitoredTask.on_failure``'s log.
    sensitive_kwargs=frozenset({"context"}),
)
def send_allauth_email_task(
    self,
    *,
    type_key: str,
    address: str,
    language: str,
    user_pk: int | None,
    context: dict[str, str],
) -> dict[str, object]:
    """Send one allauth mail through the email pipeline.

    Queued by ``UserAccountAdapter.send_mail`` so allauth's SMTP
    conversation is not part of the view: a 421 from the mail server is a
    retry here, not a 500 from sign-up. A transport failure propagates
    (``send_email`` re-raises it) for the retry policy above.

    An account deleted between the request and this task gets no mail.
    """
    user = None
    if user_pk is not None:
        user = UserAccount.objects.filter(pk=user_pk).first()
        if user is None:
            logger.warning(
                "send_allauth_email_task: account %s is gone, %s not sent",
                user_pk,
                type_key,
            )
            return {"status": "skipped", "reason": "account_deleted"}
    deliveries = send_email(
        type_key,
        AllauthMail(
            address=address, language=language, user=user, context=context
        ),
    )
    return {"status": "sent" if was_sent(deliveries) else "skipped"}


@celery_app.task(
    base=MonitoredTask,
    name="core.tasks.send_inactive_user_notifications",
    max_retries=3,
    soft_time_limit=600,
    time_limit=900,
    autoretry_for=MAIL_TRANSIENT_ERRORS,
    retry_backoff=True,
)
def send_inactive_user_notifications() -> dict[str, Any]:
    """
    Send re-engagement emails to inactive users who have bought from the
    store (``emails.customers``).

    Limits to ``REENGAGEMENT_EMAIL_MAX_COUNT`` emails per user with a
    ``REENGAGEMENT_EMAIL_COOLDOWN_DAYS`` cooldown between sends (both
    extra settings). Uses iterator() for memory-efficient processing.

    Returns:
        Dictionary with task execution statistics
    """
    now = timezone.now()
    max_emails = store_setting("REENGAGEMENT_EMAIL_MAX_COUNT")
    cooldown_days = store_setting("REENGAGEMENT_EMAIL_COOLDOWN_DAYS")
    inactive_days = store_setting("INACTIVE_USER_THRESHOLD_DAYS")
    cutoff_date = now - timedelta(days=inactive_days)
    cooldown_cutoff = now - timedelta(days=cooldown_days)

    # Who opted out is the pipeline's to decide (``EmailOptOut``). So is who
    # never bought; leaving them out here spares a logged skip each, every run.
    inactive_users_qs = (
        accounts_that_bought(UserAccount.objects.all())
        .filter(
            last_login__lt=cutoff_date,
            is_active=True,
            email__isnull=False,
            email__gt="",
            reengagement_email_count__lt=max_emails,
        )
        .exclude(
            last_reengagement_email_at__gt=cooldown_cutoff,
        )
        .only("id", "email", "first_name", "username")
    )

    success_count = 0
    failed_emails: list[dict[str, Any]] = []
    total_users = 0
    timed_out = False

    logger.info("Starting to send emails to inactive users")

    for user in inactive_users_qs.iterator(chunk_size=200):
        total_users += 1

        try:
            deliveries = send_email("user.reengagement", user)
            if not was_sent(deliveries):
                if deliveries[0].status in (
                    Status.SKIPPED_FEATURE_OFF,
                    Status.SKIPPED_SWITCHED_OFF,
                ):
                    # The whole run is off (not scheduled, or the store
                    # switched the mail off): nobody is written to.
                    logger.info(
                        "Re-engagement run stopped: %s", deliveries[0].status
                    )
                    break
                # Opted out through the one-click link: not counted as a
                # send, so the cooldown and the count stay as they were.
                continue

            User.objects.filter(pk=user.pk).update(
                reengagement_email_count=F("reengagement_email_count") + 1,
                last_reengagement_email_at=now,
            )

            success_count += 1

            if success_count % 100 == 0:
                logger.info(f"Sent {success_count} emails so far...")

        except SoftTimeLimitExceeded:
            # Caught BEFORE the generic arm, and it has to be: Celery
            # raises this INSIDE the task at ``soft_time_limit``, it is
            # an ordinary ``Exception`` subclass, and it is raised ONCE.
            # Landing in the per-user handler below, it was recorded as
            # "failed to send email to user X" and the loop carried on —
            # so the soft limit bought nothing and the run continued to
            # the hard ``time_limit``, where Celery kills the worker
            # process outright. That is the outcome the soft limit
            # exists to prevent, and the kill also loses the summary and
            # the in-flight user's bookkeeping.
            #
            # Stopping is safe and self-resuming rather than a failure:
            # every user emailed already has ``last_reengagement_email_at``
            # set, so the next scheduled run excludes them by the
            # cooldown and continues from here. Re-raising instead would
            # hand ``autoretry_for`` a full rescan that can
            # only time out again.
            timed_out = True
            logger.error(
                "Re-engagement run hit its soft time limit after %s users "
                "(%s sent). The next scheduled run resumes from here.",
                total_users,
                success_count,
            )
            break
        except Exception as e:
            logger.error(
                f"Failed to send email to user {user.pk}",
                extra={"user_id": user.pk, "error": str(e)},
            )
            failed_emails.append(
                {
                    "user_id": user.pk,
                    "email": (user.email or "")[:3] + "***",
                    "error": str(e),
                }
            )

            if len(failed_emails) > _MAX_REENGAGEMENT_FAILURES:
                logger.error("Too many email failures, stopping task")
                break

    message = f"Sent {success_count} re-engagement emails to inactive users"
    logger.info(
        message,
        extra={
            "total_users": total_users,
            "emails_sent": success_count,
            "failed_count": len(failed_emails),
            "timed_out": timed_out,
        },
    )

    return {
        "status": "completed",
        "message": message,
        "total_users": total_users,
        "emails_sent": success_count,
        "failed": len(failed_emails),
        "failed_details": failed_emails[:10],
        "timed_out": timed_out,
    }
