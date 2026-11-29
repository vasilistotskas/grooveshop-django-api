"""A store's AI usage and the monthly budget it is held to.

The agent gateway reports each model turn here and asks whether the
store may start another (``tenant.views.tenant_ai_usage``). Django is
the one record: ``AIUsage`` rows, summed over the calendar month in
``TIME_ZONE``. A store whose month reached
``Tenant.ai_monthly_token_budget`` is exhausted; the turn that crossed
it was already answered, the next one is refused by the gateway. The
budget renews at the start of the next month in ``TIME_ZONE``
(``resets_at``), which only Django knows: the gateway passes it on with
its refusal, and nobody computes it again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time

from django.db import connection
from django.db.models import F, Sum
from django.utils import timezone

from tenant.enum import AIFeature
from tenant.models import AIUsage, Tenant


@dataclass(frozen=True)
class AIBudget:
    month_tokens: int
    monthly_token_budget: int | None
    exhausted: bool
    resets_at: datetime


def _month_start(today: date) -> date:
    return today.replace(day=1)


def resets_at(today: date) -> datetime:
    """When the month of *today* ends: midnight of the next month's first
    day in ``TIME_ZONE``."""
    if today.month == 12:
        next_month = date(today.year + 1, 1, 1)
    else:
        next_month = date(today.year, today.month + 1, 1)
    return timezone.make_aware(datetime.combine(next_month, time.min))


def month_tokens(tenant: Tenant, today: date | None = None) -> int:
    """Input plus output tokens the store spent this calendar month."""
    today = today or timezone.localdate()
    total = AIUsage.objects.filter(
        tenant=tenant, day__gte=_month_start(today), day__lte=today
    ).aggregate(total=Sum(F("input_tokens") + F("output_tokens")))["total"]
    return total or 0


def budget(tenant: Tenant, today: date | None = None) -> AIBudget:
    today = today or timezone.localdate()
    spent = month_tokens(tenant, today)
    cap = tenant.ai_monthly_token_budget
    return AIBudget(
        month_tokens=spent,
        monthly_token_budget=cap,
        exhausted=cap is not None and spent >= cap,
        resets_at=resets_at(today),
    )


# One statement, so two gateway pods reporting the same store, day,
# feature and model at once both count: a read followed by a write would
# lose one of them.
_UPSERT = f"""
INSERT INTO {AIUsage._meta.db_table}
    (tenant_id, day, feature, model, input_tokens, output_tokens, requests)
VALUES (%s, %s, %s, %s, %s, %s, 1)
ON CONFLICT (tenant_id, day, feature, model) DO UPDATE SET
    input_tokens = {AIUsage._meta.db_table}.input_tokens
        + EXCLUDED.input_tokens,
    output_tokens = {AIUsage._meta.db_table}.output_tokens
        + EXCLUDED.output_tokens,
    requests = {AIUsage._meta.db_table}.requests + 1
"""


def record_usage(
    tenant: Tenant,
    *,
    feature: AIFeature,
    model: str,
    input_tokens: int,
    output_tokens: int,
) -> AIBudget:
    """Add one model turn to today's row and answer the month after it."""
    today = timezone.localdate()
    with connection.cursor() as cursor:
        cursor.execute(
            _UPSERT,
            [
                tenant.pk,
                today,
                feature,
                model,
                input_tokens,
                output_tokens,
            ],
        )
    return budget(tenant, today)
