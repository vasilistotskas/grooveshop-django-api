import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from core import celery_app
from core.cache import invalidation
from core.monitored_task import MonitoredTask
from core.retention import delete_in_batches
from core.retry import TRANSIENT_DB_ERRORS, TRANSIENT_ERRORS
from core.utils.tenant_urls import storefront_path
from loyalty import reading, referrals
from loyalty.models import ReadingStreak
from loyalty.models.tier import LoyaltyTier
from loyalty.services import LoyaltyService
from notification.enum import (
    NotificationCategoryEnum,
    NotificationKindEnum,
    NotificationTypeEnum,
)
from notification.services import create_user_notification
from order.models.order import Order
from tenant.celery import TenantTask, run_for_all_tenants
from user.models.account import UserAccount

logger = logging.getLogger(__name__)


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def process_order_points(self, order_id: int) -> dict:
    """Award points for completed order. Idempotent — checks for existing EARN transactions."""
    try:
        order = Order.objects.select_related("user").get(id=order_id)
    except Order.DoesNotExist:
        logger.error("Order %s not found for loyalty points", order_id)
        return {"status": "error", "reason": "order_not_found"}

    total_points = LoyaltyService.award_order_points(order_id)

    # Tier is recalculated inside award_order_points (from the freshly
    # updated XP); the new-customer bonus does not affect XP, so no further
    # recalculation is needed here.
    bonus_points = 0
    if total_points > 0 and order.user_id:
        bonus_points = LoyaltyService.check_new_customer_bonus(
            order.user, order
        )

    # Whatever the order earned: an order worth no points is a first order
    # too.
    if order.user_id:
        referrals.settle(order.user_id)

    return {
        "status": "success",
        "order_id": order_id,
        "points_awarded": total_points,
        "bonus_points": bonus_points,
    }


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=5,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def reverse_order_points(self, order_id: int) -> dict:
    """Reverse points for canceled/refunded order."""
    if not Order.objects.filter(id=order_id).exists():
        logger.error("Order %s not found for loyalty reversal", order_id)
        return {"status": "error", "reason": "order_not_found"}

    # Tier is recalculated inside reverse_order_points (from the freshly
    # updated XP on the locked user row).
    total_reversed = LoyaltyService.reverse_undone_order(order_id)
    # After the reversal above (``referrals.take_back`` says why).
    total_reversed += referrals.take_back(order_id)

    return {
        "status": "success",
        "order_id": order_id,
        "points_reversed": total_reversed,
    }


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def sync_loyalty_pause() -> dict:
    """The store switched loyalty off or on: open or close the pause
    that keeps points from ageing while it is off."""
    LoyaltyService.sync_pause()
    return {"status": "success"}


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def process_points_expiration() -> dict:
    """Daily periodic task to expire old points."""
    count = LoyaltyService.process_expiration()

    return {
        "status": "success",
        "transactions_created": count,
    }


@celery_app.task(
    base=MonitoredTask,
    bind=True,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def notify_loyalty_tier_up_live(self, user_id: int) -> dict:
    """Fire a celebratory live notification on a real tier promotion.

    The caller (loyalty signal handler) is already responsible for
    confirming the direction is ``"up"`` — we only re-read the user
    here to get a fresh tier name for the message body without trusting
    a stale name that was captured at dispatch time.
    """
    try:
        user = UserAccount.objects.select_related("loyalty_tier").get(
            id=user_id
        )
    except UserAccount.DoesNotExist:
        logger.warning(
            "notify_loyalty_tier_up_live: user %s not found", user_id
        )
        return {"status": "skipped", "reason": "user_not_found"}

    tier: LoyaltyTier | None = user.loyalty_tier
    tier_name = (
        tier.safe_translation_getter("name", any_language=True) if tier else ""
    ) or ""

    loyalty_url = storefront_path("/account/loyalty")

    create_user_notification(
        user,
        kind=NotificationKindEnum.SUCCESS,
        category=NotificationCategoryEnum.PROMOTION,
        notification_type=NotificationTypeEnum.LOYALTY_TIER_UP,
        link=loyalty_url,
        translations={
            "en": {
                "title": f"You're now {tier_name}!"
                if tier_name
                else "Tier upgraded!",
                "message": (
                    "Your loyalty tier just went up — tap to see the new "
                    "benefits you've unlocked."
                ),
            },
            "el": {
                "title": (
                    f"Ανέβηκες στο {tier_name}!"
                    if tier_name
                    else "Νέο επίπεδο πιστότητας!"
                ),
                "message": (
                    "Το επίπεδο πιστότητάς σου ανέβηκε — δες τα νέα "
                    "προνόμια που ξεκλείδωσες."
                ),
            },
        },
    )
    return {"status": "sent", "user_id": user_id}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
)
def purge_expired_reading_streaks() -> int:
    """A badge chosen before the first read has no last reading date."""
    cutoff = timezone.localdate() - timedelta(
        days=settings.LOYALTY_STREAK_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        ReadingStreak.objects.filter(last_read__lt=cutoff)
    )
    # With rewards off, deleting the last record changes the served policy.
    if (
        deleted
        and reading.current_terms() is None
        and not ReadingStreak.objects.exists()
    ):
        invalidation.mark_surface_stale("page_config")
    return deleted


@celery_app.task(
    base=TenantTask, name="tenant.tasks.fanout_purge_expired_reading_streaks"
)
def fanout_purge_expired_reading_streaks():
    return run_for_all_tenants(
        "loyalty.tasks.purge_expired_reading_streaks", include_suspended=True
    )
