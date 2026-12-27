"""What the store's rows prove about the offers of the last 30 days.

For the one backfill of ``ProductOfferSpell`` (``offer_backfill``), whose rows
are legal evidence: a time that nothing dates is named, never assumed.

* **Whether promotions were on**: the admin's log of the store's switch, and
  the history of the plan's. Nothing else says since when.
* **What a promotion offered**: its row since it was last saved, its lists
  included (``promotion.signals`` moves ``updated_at`` with them; before that
  release the admin and the AI apps saved the promotion before its lists), and
  its code's row since the code was.
* **Whether uses were left**: a limit the uses never reached, or none made or
  given back since.
* **Which categories a promotion covered**: the tree above a category since
  the last save of one in it.

What leaves no row cannot be named: a promotion that was deleted, a use that
staff deleted, a row changed by hand in the database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, Exists, F, Min, OuterRef, Q
from extra_settings.models import Setting

from product.models.category import ProductCategory
from product.pricing.constants import REFERENCE_WINDOW
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import PromotionTrigger
from promotion.models import Promotion, PromotionCode, PromotionRedemption
from promotion.offers import OFFERS_PRICE, load_offered_promotions
from tenant.membership import bound_tenant
from tenant.permissions import IsPromotionsRuntimeEnabled


class Undated(StrEnum):
    """Why nothing is recorded for a promotion that may have run."""

    SWITCH = "nothing says that promotions were switched on then"
    SAVED = (
        "it, or its code, was saved since: what it offered before that, if "
        "anything, left no row"
    )
    USES = "its uses reached a limit, or may have"
    NO_CODE = "it has no code left"


@dataclass(frozen=True, slots=True)
class KnownOffer:
    """A promotion and the time its rows prove it was offered as it is."""

    promotion: Promotion
    since: datetime
    until: datetime
    #: It may have been offered in the 30 days before ``since`` too, on terms
    #: nobody recorded.
    unknown_before: bool

    def covers(self, start: datetime, end: datetime) -> bool:
        return self.since <= start and end <= self.until


@dataclass
class OfferEvidence:
    #: The moment it is read for: a promotion that runs is known until then.
    now: datetime
    #: Since when promotions are on, or ``None`` when nothing proves it.
    switched_on: datetime | None
    known: list[KnownOffer] = field(default_factory=list)
    #: The other promotions that may have run, and why no time is proven.
    undated: dict[int, Undated] = field(default_factory=dict)


def offers_of_the_last_30_days(now: datetime) -> OfferEvidence:
    cutoff = now - REFERENCE_WINDOW
    evidence = OfferEvidence(now, _switched_on())
    # One saved in those days may have had other terms or dates before.
    may_have_run = Promotion.objects.filter(
        Q(
            OFFERS_PRICE,
            Q(starts_at__isnull=True) | Q(starts_at__lt=now),
            Q(ends_at__isnull=True) | Q(ends_at__gt=cutoff),
            is_active=True,
        )
        | Q(updated_at__gt=cutoff)
    )
    offered = {
        promotion.pk: promotion
        for promotion in load_offered_promotions(
            may_have_run.filter(is_active=True)
        )
    }
    # Read after the lists, which a change of one moves too: of a promotion
    # changed since *now*, before or after its lists were read, no time is
    # proven.
    saved_at = dict(
        Promotion.objects.filter(pk__in=offered).values_list("pk", "updated_at")
    )
    limits = _Limits(cutoff)
    # An automatic one may hold codes left from when it needed one.
    code_since = dict(
        PromotionCode.objects.publishable()
        .filter(promotion__in=offered, promotion__trigger=PromotionTrigger.CODE)
        .exclude(pk__in=limits.codes)
        .order_by()
        .values("promotion_id")
        .annotate(since=Min("updated_at"))
        .values_list("promotion_id", "since")
    )
    for promotion in offered.values():
        why = _undated(promotion, evidence.switched_on, limits, code_since)
        if why is None and evidence.switched_on is not None:
            began = max(
                promotion.created_at,
                promotion.starts_at or promotion.created_at,
            )
            since = max(
                began,
                saved_at.get(promotion.pk, now),
                code_since.get(promotion.pk, began),
                evidence.switched_on,
            )
            until = min(now, promotion.ends_at or now)
            if since < until:
                evidence.known.append(
                    KnownOffer(
                        promotion,
                        since,
                        until,
                        unknown_before=began < since and since > cutoff,
                    )
                )
                continue
            why = Undated.SAVED
        if why is not None:
            evidence.undated[promotion.pk] = why
    evidence.undated |= _not_offered_now(
        may_have_run.exclude(pk__in=offered), limits, cutoff
    )
    return evidence


def _undated(
    promotion: Promotion,
    switched_on: datetime | None,
    limits: _Limits,
    code_since: dict[int, datetime],
) -> Undated | None:
    if switched_on is None:
        return Undated.SWITCH
    if promotion.pk in limits.promotions or (
        promotion.trigger == PromotionTrigger.CODE
        and promotion.pk not in code_since
    ):
        return Undated.USES
    return None


def _not_offered_now(promotions, limits: _Limits, cutoff: datetime):
    """Those of *promotions*, which everybody is not offered now, that may
    have been in the last 30 days."""
    codes = PromotionCode.objects.filter(promotion_id=OuterRef("pk"))
    found: dict[int, Undated] = {}
    for pk, trigger, updated_at, code_saved, code_used_up, has_code in (
        promotions.annotate(
            code_saved=Exists(codes.filter(updated_at__gt=cutoff)),
            code_used_up=Exists(codes.filter(pk__in=limits.codes)),
            has_code=Exists(codes),
        )
        .order_by("pk")
        .values_list(
            "pk",
            "trigger",
            "updated_at",
            "code_saved",
            "code_used_up",
            "has_code",
        )
    ):
        by_code = trigger == PromotionTrigger.CODE
        if updated_at > cutoff or (by_code and code_saved):
            found[pk] = Undated.SAVED
        elif pk in limits.promotions or (by_code and code_used_up):
            found[pk] = Undated.USES
        elif by_code and not has_code:
            found[pk] = Undated.NO_CODE
    return found


class _Limits:
    """The promotions and codes whose uses may have reached their limit in
    the last 30 days: every use there is, given back or not, reaches it, and
    one was made or given back since *cutoff*."""

    def __init__(self, cutoff: datetime) -> None:
        recent = PromotionRedemption.objects.filter(
            Q(created_at__gt=cutoff) | Q(order__status_updated_at__gt=cutoff)
        )

        def reached(rows, limit: str, column: str) -> set[int]:
            return set(
                rows.filter(**{f"{limit}__isnull": False})
                .annotate(uses=Count("redemptions", distinct=True))
                .filter(
                    Exists(recent.filter(**{column: OuterRef("pk")})),
                    uses__gte=F(limit),
                )
                .values_list("pk", flat=True)
            )

        self.promotions = reached(
            Promotion.objects.all(), "usage_limit_total", "promotion_id"
        )
        self.codes = reached(
            PromotionCode.objects.all(), "usage_limit", "code_id"
        )


def _switched_on() -> datetime | None:
    """Since when promotions are on: the last time staff saved the store's
    switch in the admin, or the plan's came on, whichever is later."""
    if not PromotionEngine.is_enabled():
        return None
    setting = Setting.objects.filter(
        name=IsPromotionsRuntimeEnabled.setting_key
    ).first()
    if setting is None:
        return None
    saved = (
        LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(Setting),
            object_id=str(setting.pk),
        )
        .order_by("-action_time")
        .values_list("action_time", flat=True)
        .first()
    )
    if saved is None:
        return None
    tenant = bound_tenant()
    if tenant is None:
        # A schema with no tenant row is not plan-gated.
        return saved
    # Every save of the store's row leaves one here, kept for a year. With
    # none left the flag is what it was all that time.
    history = list(
        tenant.history.order_by("history_date", "history_id").values_list(
            "history_date", "promotions_enabled"
        )
    )
    if not history:
        return saved
    planned: datetime | None = None
    for at, enabled in history:
        if not enabled:
            planned = None
        elif planned is None:
            planned = at
    return None if planned is None else max(saved, planned)


def tree_dates() -> dict[int, datetime]:
    """For each category, since when it has the categories above it that it
    has now: moving one saves it."""
    rows = {
        pk: (parent_id, updated_at)
        for pk, parent_id, updated_at in ProductCategory.objects.order_by(
            "tree_id", "lft"
        ).values_list("pk", "parent_id", "updated_at")
    }
    dates: dict[int, datetime] = {}
    # Tree order: a parent comes before its children.
    for pk, (parent_id, updated_at) in rows.items():
        above = dates.get(parent_id, updated_at)
        dates[pk] = max(updated_at, above)
    return dates
