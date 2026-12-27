"""What each offer listed on a product's page is for one piece of it: the price
the checkout charges with it, and the earlier price that may stand beside that.

An offer that asks for nothing more is a price reduction like the one of the
page (``docs/offered-prices.md``, "The offer's row on the product's page"). A
reduction is announced only for the lowest price everybody can pay now, as the
two price records prove it (``product.pricing.service.lowest_offer_now``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from product.models.product import Product
from product.pricing.evaluation import announced_discount_percent
from product.pricing.per_unit import PricePerUnit
from product.pricing.service import lowest_offer_now
from promotion.engine.evaluation import PromotionEngine
from promotion.enum import ProductOfferStanding, PromotionTrigger
from promotion.models import Promotion
from promotion.offers import PricePromotions


@dataclass(frozen=True, slots=True)
class OfferPrice:
    """One piece in a cart of its own, with the offer."""

    price: Decimal
    #: ``None`` when no reduction may be announced beside it.
    prior_price: Decimal | None
    #: Both for one kilogram, litre and so on, where the pack says what it
    #: holds.
    per_unit: PricePerUnit | None

    @property
    def announced_discount_percent(self) -> int | None:
        return announced_discount_percent(self.prior_price, self.price)


@dataclass(frozen=True, slots=True)
class OfferOfOnePiece:
    standing: ProductOfferStanding
    #: When the first of the promotions this rests on ends: the offer's own,
    #: and those its cart gets, listed on the page or not. ``None`` when none
    #: of them has an end.
    valid_until: datetime | None
    #: With ``PRICE`` alone.
    price: OfferPrice | None = None


def offers_of_one_piece(
    product: Product, rows: Sequence[Promotion], *, live: Sequence[Promotion]
) -> dict[int, OfferOfOnePiece]:
    """By promotion, what each of *rows* is for one piece of *product*.

    *live* are all a shopper may be told of now, *rows* among them, as
    ``promotion.offers.load_listed_promotions`` reads them: the lowest price
    and the cart are judged from them all."""
    unit_price = product.final_price
    reductions = PromotionEngine.earned_by_one(
        (promotion for promotion in rows if promotion.offers_price),
        product,
        unit_price,
    )
    found = {
        promotion.pk: OfferOfOnePiece(
            ProductOfferStanding.TERMS, promotion.ends_at
        )
        for promotion in rows
    }
    if not product.is_offered:
        return found | {
            promotion.pk: OfferOfOnePiece(
                ProductOfferStanding.UNAVAILABLE, promotion.ends_at
            )
            for promotion in reductions
        }
    if not reductions:
        return found
    carts = PromotionEngine.single_unit_carts(
        [
            (
                promotion,
                promotion.publishable_codes[0]
                if promotion.trigger == PromotionTrigger.CODE
                else None,
            )
            for promotion in reductions
        ],
        automatic=[
            promotion
            for promotion in live
            if promotion.trigger == PromotionTrigger.AUTOMATIC
        ],
        product=product,
        unit_price=unit_price,
    )
    lowest = lowest_offer_now(
        product,
        PricePromotions.of(
            promotion for promotion in live if promotion.offers_price
        ),
    )
    for promotion in reductions:
        cart = carts[promotion.pk]
        if not cart:
            # Nothing comes off one piece, by this offer or another: a free
            # product, or a percentage that is less than a cent of it.
            continue
        valid_until = _first_end(
            [promotion, *(entry.promotion for entry in cart)]
        )
        if all(entry.promotion.pk != promotion.pk for entry in cart):
            found[promotion.pk] = OfferOfOnePiece(
                ProductOfferStanding.OUTDONE, valid_until
            )
            continue
        price = unit_price.amount - sum(entry.amount.amount for entry in cart)
        prior_price = (
            lowest.prior_price
            if lowest is not None and lowest.price == price
            else None
        )
        found[promotion.pk] = OfferOfOnePiece(
            ProductOfferStanding.PRICE,
            valid_until,
            OfferPrice(
                price,
                prior_price,
                product.price_per_unit_at(price, prior_price),
            ),
        )
    return found


def _first_end(promotions: Iterable[Promotion]) -> datetime | None:
    return min(
        (promotion.ends_at for promotion in promotions if promotion.ends_at),
        default=None,
    )
