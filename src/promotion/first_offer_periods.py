"""The first rows of ``OfferPeriod``: since when each promotion that runs as
the table arrives has offered what it does.

A row says since when the terms of an offer run, and it is legal evidence. So
the first ones begin where the store's own rows prove that it was offered, and
one that nothing dates begins with the release. It may have begun earlier
(``OfferPeriod.began_after``). What proves it:

* **promotions were on**: the admin's log of the store's switch, and the
  history of the plan's;
* **what a promotion offered**: its row since it was last saved, its lists
  included (``promotion.signals`` moves ``updated_at`` with them);
* **its code was published**: the code's row since it was last saved;
* **uses were left**: a limit that all its uses together, given back or not,
  never reached;
* **which categories it covers**: the tree above a category since the last
  save of one in it.

``manage.py start_offer_periods`` runs it, a step of ``prepare_release``, until
a release that keeps the rows has served (#1474). ``docs/offered-prices.md``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from django import db
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, F, Min
from django.utils import timezone
from django_tenants import utils as tenant_utils
from extra_settings.models import Setting

from core.db.serving_migrations import read_serving
from product.models.category import ProductCategory
from product.models.product import Product
from promotion.enum import PromotionTrigger
from promotion.models import OfferPeriod, Promotion, PromotionCode
from promotion.offer_periods import note_recorded_until, record_offer_periods
from tenant.membership import bound_tenant
from tenant.migration_helpers import AFTER_THE_DEPLOY
from tenant.models import DeferredDispatch
from tenant.permissions import IsPromotionsRuntimeEnabled
lazy from product.tasks import reevaluate_price_episodes

#: The migration that made the table: a release that has it keeps the rows.
_KEEPS_THE_ROWS = ("promotion", "0012_offer_period")


class Undated(StrEnum):
    """Why nothing proves that a promotion was offered before the release."""

    SWITCH = "nothing says since when promotions are on"
    USES = "its uses reached a limit once, and may have been given back since"
    SAVED = "it was changed during this step"


@dataclass(slots=True)
class FirstPeriods:
    """The promotions that run: since when, or why that is not known."""

    since: dict[int, datetime] = field(default_factory=dict)
    undated: dict[int, Undated] = field(default_factory=dict)


def rows_are_kept() -> bool:
    """Whether every release that serves, or may have since one was last
    confirmed to (``core.db.serving_migrations``), keeps the rows.

    One that keeps none leaves them saying that an offer ran on through a
    break: the release before, when the pods of a new one never came up, or
    one it was rolled back to. Begun anew, a row is never too early.

    Asked of ``public``, which has a record of every migration. A store made
    since has none of its own yet, and its rows are right from the first."""
    with tenant_utils.schema_context(tenant_utils.get_public_schema_name()):
        record, markers = read_serving(db.connection)
    return all(_KEEPS_THE_ROWS in keys for keys in (record or (), *markers))


@transaction.atomic
def start_offer_periods() -> FirstPeriods:
    """Begin the rows of the store anew. Those there are from a deploy that
    stopped, or was rolled back, and nobody has kept them since.

    The price records are worked out with them from this moment on. Of the
    time before, they can be told later than the truth."""
    OfferPeriod.objects.all().delete()
    record_offer_periods()
    note_recorded_until(timezone.now())
    # The dates are read after the rows: a promotion changed in between has a
    # later one than its row.
    rows = list(OfferPeriod.objects.order_by("promotion_id"))
    found = FirstPeriods()
    if not rows:
        return found
    dates = _Dates([row.promotion_id for row in rows])
    for row in rows:
        since = dates.of(row)
        if isinstance(since, Undated):
            found.undated[row.promotion_id] = since
        else:
            found.since[row.promotion_id] = row.valid_from = since
        # Each can have run for longer, and nobody compared them meanwhile.
        row.began_after = None
    OfferPeriod.objects.bulk_update(rows, ["valid_from", "began_after"])
    return found


def queue_price_run() -> None:
    """Have every price of the store recorded once the new release serves.

    What it offers is kept right from its first change or run on, and the
    release before notes none of the changes made until its pods are gone.
    One run waits, however many times the deploy is tried.
    """
    if not Product._base_manager.exists():
        return
    schema_name = db.connection.schema_name
    due = timezone.now() + AFTER_THE_DEPLOY
    waiting = DeferredDispatch.objects.filter(
        task_name=reevaluate_price_episodes.name, schema_name=schema_name
    )
    if not waiting.update(next_attempt_at=due):
        DeferredDispatch.objects.create(
            task_name=reevaluate_price_episodes.name,
            headers={"_schema_name": schema_name},
            schema_name=schema_name,
            next_attempt_at=due,
        )


class _Dates:
    """What the store's rows prove about the promotions *offered* now."""

    def __init__(self, offered: Collection[int]) -> None:
        self.switched_on = _switched_on()
        self.saved_at = dict(
            Promotion.objects.filter(pk__in=offered).values_list(
                "pk", "updated_at"
            )
        )
        self.used_up = set(
            Promotion.objects.filter(
                pk__in=offered, usage_limit_total__isnull=False
            )
            .annotate(uses=Count("redemptions"))
            .filter(uses__gte=F("usage_limit_total"))
            .values_list("pk", flat=True)
        )
        used_up_codes = (
            PromotionCode.objects.filter(
                promotion__in=offered, usage_limit__isnull=False
            )
            .annotate(uses=Count("redemptions"))
            .filter(uses__gte=F("usage_limit"))
            .values("pk")
        )
        published = PromotionCode.objects.publishable().filter(
            promotion__in=offered
        )
        self.code_since = dict(
            PromotionCode.objects.filter(pk__in=published.values("pk"))
            .exclude(pk__in=used_up_codes)
            .order_by()
            .values("promotion_id")
            .annotate(since=Min("updated_at"))
            .values_list("promotion_id", "since")
        )
        self.trees = _tree_dates()

    def of(self, row: OfferPeriod) -> datetime | Undated:
        """Since when what *row* says was offered."""
        pk = row.promotion_id
        if self.switched_on is None:
            return Undated.SWITCH
        by_code = row.terms["trigger"] == PromotionTrigger.CODE
        if pk in self.used_up or (by_code and pk not in self.code_since):
            return Undated.USES
        since = max(
            self.switched_on,
            # Deleted meanwhile, it has none.
            self.saved_at.get(pk, row.valid_from),
            *([self.code_since[pk]] if by_code else []),
            *self._categories_since(row),
        )
        return since if since < row.valid_from else Undated.SAVED

    def _categories_since(self, row: OfferPeriod) -> list[datetime]:
        """A category moved into one it covers changed what it offers there.
        One moved out of a category it leaves out can be any."""
        if row.terms["excluded_categories"]:
            return list(self.trees.values())
        return [
            self.trees.get(pk, row.valid_from) for pk in row.terms["categories"]
        ]


def _switched_on() -> datetime | None:
    """Since when promotions are on: the last time staff saved the store's
    switch in the admin, or the plan's came on, whichever is later."""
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


def _tree_dates() -> dict[int, datetime]:
    """For each category, since when it has the categories above it that it
    has now: moving one saves it."""
    dates: dict[int, datetime] = {}
    # Tree order: a parent comes before its children.
    for pk, parent_id, updated_at in ProductCategory.objects.order_by(
        "tree_id", "lft"
    ).values_list("pk", "parent_id", "updated_at"):
        dates[pk] = max(updated_at, dates.get(parent_id, updated_at))
    return dates
