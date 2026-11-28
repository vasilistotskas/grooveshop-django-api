"""``AIUsage``: the tokens a store's own AI key spent, per day."""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from tenant.enum import AIFeature
from tenant.models.tenant import Tenant


class AIUsage(models.Model):
    """Tokens one store spent on one feature and model in one day.

    The agent gateway reports every model turn
    (``POST /api/v1/tenant/ai-usage``, ``tenant.ai_usage.record_usage``),
    and the month's sum is what ``Tenant.ai_monthly_token_budget`` is
    held to. This table is the one record of AI usage: the gateway keeps
    no counter of its own. No prompt text and no customer data is stored.

    Kept apart from ``Tenant`` because saving a ``Tenant`` bumps its
    ``cache_generation``: a usage report must not evict the store's
    caches. Lives in the PUBLIC schema (``tenant`` is SHARED_APPS-only).
    """

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="ai_usage",
        verbose_name=_("Store"),
    )
    day = models.DateField(_("Day"))
    feature = models.CharField(
        _("Feature"), max_length=32, choices=AIFeature.choices
    )
    model = models.CharField(_("Model"), max_length=128)
    input_tokens = models.PositiveBigIntegerField(_("Input tokens"))
    output_tokens = models.PositiveBigIntegerField(_("Output tokens"))
    requests = models.PositiveIntegerField(_("Model turns"))

    class Meta:
        verbose_name = _("AI usage")
        verbose_name_plural = _("AI usage")
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "day", "feature", "model"],
                name="tenant_aiusage_one_row_per_day",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.tenant} {self.day} {self.feature} {self.model}"
