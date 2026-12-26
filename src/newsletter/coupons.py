"""The coupons a campaign shows: an offer of the store's whose code any
shopper may be told, as on its offers page."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.db.models import Prefetch
from django.utils.translation import gettext

from core.utils.dates import last_day
from newsletter.blocks import blocks_of
from promotion.managers.promotion import PromotionQuerySet
from promotion.models import Promotion, PromotionCode
from tenant import features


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
        """The last day it can be used (``core.utils.dates``)."""
        ends_at = self.offer.ends_at
        return None if ends_at is None else last_day(ends_at)

    def conditions(self) -> list[str]:
        """What the basket needs for it, each in a few words, in the active
        language."""
        found = []
        if self.offer.min_subtotal is not None:
            found.append(
                gettext("For orders of %(amount)s or more")
                % {"amount": self.offer.min_subtotal}
            )
        if (count := self.offer.min_quantity or 1) > 1:
            found.append(
                gettext("For %(count)d or more of its products")
                % {"count": count}
            )
        if self.offer.first_order_only:
            found.append(gettext("Only for a first order"))
        return found

    def holds(self, start: datetime, end: datetime) -> bool:
        """Whether it can be used from *start* to *end*."""
        starts, ends = self.offer.starts_at, self.offer.ends_at
        return (starts is None or starts <= start) and (
            ends is None or ends > end
        )


def showable_offers() -> PromotionQuerySet:
    """The offers a campaign may show, those that start later or ended too:
    none while the store has its offers switched off, when the checkout takes
    no code and there is no offers page."""
    if not features.feature_on("promotions"):
        return Promotion.objects.none()
    return (
        Promotion.objects.filter(is_active=True)
        .with_public_code()
        .with_translations()
    )


def coupon_of(promotion_id: int) -> Coupon | None:
    offer = (
        showable_offers()
        .filter(pk=promotion_id)
        .prefetch_related(
            Prefetch(
                "codes",
                queryset=PromotionCode.objects.publishable().order_by("pk"),
                to_attr="publishable_codes",
            )
        )
        .first()
    )
    # The codes are read after the offer: its last use may fall in between.
    codes = [] if offer is None else vars(offer)["publishable_codes"]
    if offer is None or not codes:
        return None
    return Coupon(offer=offer, code=codes[0].code)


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
