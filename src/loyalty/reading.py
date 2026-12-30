"""One reading day for a verified account, irrespective of the article."""

from dataclasses import dataclass
from datetime import date
from uuid import uuid5

from allauth.account.models import EmailAddress
from django.db import transaction
from django.utils import timezone

from core import store_settings
from core.cache import invalidation
from core.utils.i18n import active_language_code
from loyalty import descriptions
from loyalty.models import ReadingStreak
from loyalty.services import LoyaltyService
from loyalty.streak import Run, advance, current
from tenant import features
from user.models.account import UserAccount


@dataclass(frozen=True)
class Terms:
    points: int
    target: int
    grace: int


def _configured_terms() -> Terms:
    values = store_settings.store_settings(
        (
            "LOYALTY_STREAK_POINTS",
            "LOYALTY_STREAK_DAYS",
            "LOYALTY_STREAK_GRACE_DAYS",
        )
    )
    return Terms(
        values["LOYALTY_STREAK_POINTS"],
        values["LOYALTY_STREAK_DAYS"],
        values["LOYALTY_STREAK_GRACE_DAYS"],
    )


def current_terms() -> Terms | None:
    terms = _configured_terms()
    if (
        terms.points
        and features.feature_on("blog")
        and LoyaltyService.is_enabled()
    ):
        return terms
    return None


def still_reading(row: ReadingStreak, today: date, terms: Terms) -> bool:
    """The badge stays while the run could still go on: the gap since the
    last read is at most one day plus the grace days this run has left
    (``terms.grace - row.grace_used``). Completing a run resets progress,
    not the badge.
    """
    if row.last_read is None:
        return False
    gap = (today - row.last_read).days
    return 0 <= gap <= 1 + max(0, terms.grace - row.grace_used)


def badge_name() -> str | None:
    """What the store calls the badge, in the language of the request; None
    while it has no name there, which hides the badge."""
    language = active_language_code().upper()
    name = store_settings.store_setting(f"LOYALTY_STREAK_BADGE_{language}")
    return name.strip() or None


def current_run(row: ReadingStreak, today: date, terms: Terms) -> Run:
    return current(
        row.last_read,
        today,
        Run(row.days, row.grace_used, row.completed),
        grace=terms.grace,
    )


def _locked_row(user: UserAccount) -> ReadingStreak | None:
    # The sweep locks the record alone. A writer must not save a copy
    # read before the sweep deleted it, restoring an expired preference.
    return ReadingStreak.objects.select_for_update().filter(user=user).first()


def progress(row: ReadingStreak, today: date, terms: Terms) -> dict:
    run = current_run(row, today, terms)
    return {
        "days": run.days,
        "longest": row.longest,
        "grace_used": run.grace_used,
        "completed": run.completed,
        "read_today": row.last_read == today,
        "show_badge": row.show_badge,
        "target": terms.target,
        "grace_days": terms.grace,
        "points": terms.points,
        "badge": badge_name(),
    }


def summary(user: UserAccount) -> dict | None:
    terms = current_terms()
    if terms is None:
        return None
    row = ReadingStreak.objects.filter(user=user).first() or ReadingStreak(
        user=user
    )
    return progress(row, timezone.localdate(), terms)


def _has_verified_email(user_id: int) -> bool:
    return EmailAddress.objects.filter(user_id=user_id, verified=True).exists()


def _verified_reader(user: UserAccount) -> UserAccount | None:
    """Require a verified address before and after locking the account."""
    if not _has_verified_email(user.pk):
        return None
    account = UserAccount.objects.select_for_update().filter(pk=user.pk).first()
    if account is None or not _has_verified_email(account.pk):
        return None
    return account


@transaction.atomic
def record_read(user: UserAccount, terms: Terms) -> dict | None:
    """Return no progress for an unverified or erased account."""
    account = _verified_reader(user)
    if account is None:
        return None
    today = timezone.localdate()
    row = _locked_row(account) or ReadingStreak(user=account)
    if row.last_read is None or today > row.last_read:
        run = advance(
            row.last_read,
            today,
            Run(row.days, row.grace_used, row.completed),
            target=terms.target,
            grace=terms.grace,
        )
        row.days = run.days
        row.grace_used = run.grace_used
        row.completed = run.completed
        row.longest = max(row.longest, run.days)
        row.last_read = today
        row.save()
        if run.completed:
            # At most one run can end on this date. The ledger's unique
            # UUID enforces that independently of the account lock.
            LoyaltyService.grant_bonus(
                account,
                terms.points,
                description=descriptions.STREAK_REWARD,
                transaction_id=uuid5(
                    account.uuid, f"reading:{today.isoformat()}"
                ),
            )
    return progress(row, today, terms)


@transaction.atomic
def set_badge(
    user: UserAccount, show: bool, terms: Terms | None
) -> dict | None:
    """With rewards off only an existing choice can be withdrawn."""
    if show and terms is None:
        return None
    if show:
        account = _verified_reader(user)
    else:
        account = (
            UserAccount.objects.select_for_update().filter(pk=user.pk).first()
        )
    if account is None:
        return None
    row = _locked_row(account)
    if terms is None:
        if row is None:
            return None
        configured = _configured_terms()
        terms = Terms(0, configured.target, configured.grace)
    row = row or ReadingStreak(user=account)
    if row.show_badge != show:
        row.show_badge = show
        row.save()
        invalidation.mark_surface_stale("blog")
    return progress(row, timezone.localdate(), terms)
