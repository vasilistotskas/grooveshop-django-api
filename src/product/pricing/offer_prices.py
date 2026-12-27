"""What one piece of a product costs with each offer its page announces, and
the earlier price that may stand beside it.

An offer that asks for nothing more is a price reduction like the one of the
page (``docs/offered-prices.md``), so its row says the price, and measures
the reduction from the lowest price everybody could pay before it began.

Worked out on read, for one product: when an offer began
(``promotion.offer_periods``) and what everybody could pay before
(``ProductPriceSpell``, ``ProductOfferSpell``) are records that are never
changed while the offer runs, so the answer stays what it was and nothing is
stored for each product and offer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.apps import apps
from django.conf import settings
from django.db.models import Max, Min
from django.utils import timezone
from djmoney.money import Money

from product.models.product import Product
from product.pricing.evaluation import (
    announced_discount_percent,
    prior_price_of_offer,
)
from product.pricing.per_unit import PricePerUnit
from product.pricing.service import load_histories
from promotion.engine.evaluation import PromotionEngine
from promotion.offer_periods import offered_since
from promotion.offers import load_price_promotions


@dataclass(frozen=True, slots=True)
class OfferPrice:
    """One piece in a cart of its own, with the offer."""

    price: Decimal
    #: ``None`` when no reduction may be announced beside it, or nobody saw
    #: the offer begin.
    prior_price: Decimal | None
    #: Both for one kilogram, litre and so on, where the pack says what it
    #: holds.
    per_unit: PricePerUnit | None

    @property
    def announced_discount_percent(self) -> int | None:
        return announced_discount_percent(self.prior_price, self.price)


def prices_with_offers(product: Product) -> dict[int, OfferPrice]:
    """By promotion, for those that are a price of *product*: they ask for
    nothing more, and the cart of one piece gets them. A product nobody can
    buy has none."""
    if not product.is_offered:
        return {}
    promotions = load_price_promotions()
    reduced = {
        promotion.pk: taken_off
        for promotion in (*promotions.automatic, *promotions.codes)
        if (
            taken_off := PromotionEngine.single_unit_discount_with(
                promotion,
                beside=promotions.automatic,
                product=product,
                unit_price=product.final_price,
            )
        )
    }
    if not reduced:
        return {}

    now = timezone.now()
    history = load_histories([product])[product.pk]
    spells = history.prices.spells

    def page_price(moment: datetime) -> Money:
        shown = next(
            (spell for spell in reversed(spells) if spell.valid_from <= moment),
            None,
        )
        return (
            product.final_price
            if shown is None
            else Money(shown.price, settings.DEFAULT_CURRENCY)
        )

    began = offered_since(reduced, product, page_price)
    in_its_category = _in_its_category_since(product, now)
    prices: dict[int, OfferPrice] = {}
    for promotion_id, taken_off in reduced.items():
        price = product.final_price.amount - taken_off
        since = began.get(promotion_id)
        if since is not None and in_its_category is not None:
            since = max(since, in_its_category)
        prior_price = (
            None
            if since is None
            else prior_price_of_offer(
                spells=spells,
                offers=history.offers.spells,
                price=price,
                since=since,
                now=now,
            )
        )
        prices[promotion_id] = OfferPrice(
            price, prior_price, product.price_per_unit_at(price, prior_price)
        )
    return prices


def _in_its_category_since(product: Product, now: datetime) -> datetime | None:
    """When *product* came into the category it has, or ``None`` when no
    history row has it in another. An offer can cover the category for longer
    than the product was in it."""
    rows = apps.get_model("product", "HistoricalProduct").objects.filter(
        id=product.pk
    )
    left = rows.exclude(category_id=product.category_id).aggregate(
        at=Max("history_date")
    )["at"]
    if left is None:
        return None
    came = rows.filter(
        category_id=product.category_id, history_date__gte=left
    ).aggregate(at=Min("history_date"))["at"]
    # A category that is deleted empties its products' without a row.
    return came or now
