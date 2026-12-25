"""The coupons a campaign shows: an offer of the store's whose code any
shopper may be told, as on its offers page."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from django.db.models import Prefetch
from django.utils import timezone

from newsletter.blocks import blocks_of
from promotion.managers.promotion import publishable_code_q
from promotion.models import Promotion, PromotionCode


@dataclass(frozen=True, slots=True)
class Coupon:
    """An offer that is switched on and has uses and a public code left,
    whenever it starts and ends."""

    offer: Promotion
    code: str

    def name(self, language: str) -> str:
        return (
            self.offer.safe_translation_getter(
                "name", language_code=language, any_language=True
            )
            or self.code
        )

    @property
    def last_day(self) -> date | None:
        """The last day, in the store's time, on which it can be used."""
        if self.offer.ends_at is None:
            return None
        last = self.offer.ends_at - timedelta(microseconds=1)
        return timezone.localtime(last).date()

    def holds(self, start: datetime, end: datetime) -> bool:
        """Whether it can be used from *start* to *end*."""
        starts, ends = self.offer.starts_at, self.offer.ends_at
        return (starts is None or starts <= start) and (
            ends is None or ends > end
        )


def coupon_of(promotion_id: int) -> Coupon | None:
    offer = (
        Promotion.objects.filter(pk=promotion_id, is_active=True)
        .with_public_code()
        .with_translations()
        .prefetch_related(
            Prefetch(
                "codes",
                queryset=PromotionCode.objects.filter(
                    publishable_code_q()
                ).order_by("pk"),
                to_attr="publishable_codes",
            )
        )
        .first()
    )
    if offer is None:
        return None
    return Coupon(offer=offer, code=vars(offer)["publishable_codes"][0].code)


def shown_coupons(
    content: Mapping[str, Any],
) -> list[tuple[int, Coupon | None]]:
    """The chosen coupon of each coupon block, by the block's place; None for
    one that can no longer be used."""
    return [
        (position, coupon_of(block.settings["promotion"]))
        for position, block in enumerate(blocks_of(content), start=1)
        if block.type.name == "coupon" and not block.is_empty
    ]


def all_hold(content: Mapping[str, Any], now: datetime) -> bool:
    return all(
        coupon is not None and coupon.holds(now, now)
        for _position, coupon in shown_coupons(content)
    )
