from __future__ import annotations

from typing import Self

from django.db.models import Count, Exists, F, OuterRef, Q
from django.utils import timezone

from core.managers import (
    TranslatableOptimizedManager,
    TranslatableOptimizedQuerySet,
)
from promotion.enum import PromotionTrigger
from promotion.managers.redemption import counted_redemption_q
lazy from promotion.models.code import PromotionCode


class PromotionQuerySet(TranslatableOptimizedQuerySet):
    def live(self) -> Self:
        """Active promotions inside their schedule window."""
        now = timezone.now()
        return self.filter(is_active=True).filter(
            Q(starts_at__isnull=True) | Q(starts_at__lte=now),
            Q(ends_at__isnull=True) | Q(ends_at__gt=now),
        )

    def automatic(self) -> Self:
        return self.filter(trigger=PromotionTrigger.AUTOMATIC)

    def within_total_limit(self) -> Self:
        """Promotions that have not reached ``usage_limit_total``.

        ``usage_limit_total`` caps the ORDERS that used the promotion,
        which is what ``PromotionRedemption`` counts — matching
        ``PromotionEngine``'s own check so no surface ever advertises an
        offer the cart would refuse with ``USAGE_LIMIT_REACHED``.
        """
        return self.annotate(
            redemption_count=Count(
                "redemptions",
                filter=counted_redemption_q("redemptions__"),
                distinct=True,
            ),
        ).filter(
            # Written as an inclusive filter rather than exclude():
            # exclude() on a nullable annotation comparison drops
            # the unlimited rows too.
            Q(usage_limit_total__isnull=True)
            | Q(redemption_count__lt=F("usage_limit_total"))
        )

    def publicly_listable(self) -> Self:
        """Promotions a shopper may be told about, unprompted.

        Shared by the discovery surfaces — the ``/offers`` page, the
        product page's offer panel, builder copy-code buttons and
        newsletter coupons — because "may we advertise this?" must have
        exactly one answer. Combine with ``live()``; this method only
        adds the code and usage-limit conditions. A limit of no use for each
        customer, which the admin accepts, leaves it to nobody.
        """
        return (
            self.within_total_limit()
            .annotate(
                has_publishable_code=Exists(
                    PromotionCode.objects.publishable().filter(
                        promotion_id=OuterRef("pk")
                    )
                )
            )
            .filter(
                # AUTOMATIC needs no code; a CODE promotion is useless
                # to a shopper without one they are allowed to see and
                # can still redeem.
                Q(trigger=PromotionTrigger.AUTOMATIC)
                | Q(has_publishable_code=True),
                Q(usage_limit_per_customer__isnull=True)
                | Q(usage_limit_per_customer__gt=0),
            )
        )

    def with_public_code(self) -> Self:
        """Those of ``publicly_listable`` whose code a shopper can type: a
        coupon promotion with a code anyone may be shown that still has uses
        left. An automatic one may hold codes left from when it was a coupon,
        which the checkout refuses. Combine with ``live()``."""
        return self.publicly_listable().filter(
            trigger=PromotionTrigger.CODE, has_publishable_code=True
        )

    def for_list(self) -> Self:
        return self.with_translations()

    def for_detail(self) -> Self:
        return self.with_translations().prefetch_related(
            "codes", "products", "categories"
        )

    def with_scope_relations(self) -> Self:
        """Prefetch every relation the scope/exclusion walk reads.

        ``promotion.engine.scope.matching_items`` and the product-page
        relation walk both touch all five per candidate, so without
        this the cost grows with the number of live promotions.
        """
        return self.prefetch_related(
            "products",
            "categories",
            "excluded_products",
            "excluded_categories",
            "get_products",
        )


class PromotionManager(TranslatableOptimizedManager):
    queryset_class = PromotionQuerySet

    def get_queryset(self) -> PromotionQuerySet:
        return PromotionQuerySet(self.model, using=self._db)

    def live(self) -> PromotionQuerySet:
        return self.get_queryset().live()

    def automatic(self) -> PromotionQuerySet:
        return self.get_queryset().automatic()
