from __future__ import annotations

from collections.abc import Collection
from typing import Self

from django.db.models import Q

from core.managers import OptimizedManager, OptimizedQuerySet
from order.closed_unpaid import closed_unpaid_q


def counted_redemption_q(prefix: str = "") -> Q:
    """The redemptions a usage limit counts: all but those of an order
    canceled before it was paid, which gave its use back
    (``order.closed_unpaid``).

    ``prefix`` reaches the redemption from a related model
    (``"redemptions__"``). Written as "no order, or not such an order": a
    redemption whose order was deleted counts, and a bare negation over
    the nullable join would drop it.
    """
    return Q(**{f"{prefix}order__isnull": True}) | ~closed_unpaid_q(
        f"{prefix}order__"
    )


class PromotionRedemptionQuerySet(OptimizedQuerySet):
    def counted(self, *, without: Collection[int]) -> Self:
        """What a usage limit is compared with. *without* are the orders
        the one being priced replaces: priced as if they did not exist."""
        rows = self.filter(counted_redemption_q())
        return rows.exclude(order_id__in=without) if without else rows


class PromotionRedemptionManager(OptimizedManager):
    queryset_class = PromotionRedemptionQuerySet

    def get_queryset(self) -> PromotionRedemptionQuerySet:
        return PromotionRedemptionQuerySet(self.model, using=self._db)

    def counted(
        self, *, without: Collection[int]
    ) -> PromotionRedemptionQuerySet:
        return self.get_queryset().counted(without=without)
