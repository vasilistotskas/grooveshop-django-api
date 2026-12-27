"""What each offer listed on a product's page is for one piece of it: the price
the checkout charges with it, and the earlier price that may stand beside that.

An offer that asks for nothing more is a price reduction like the one of the
page (``docs/offered-prices.md``, "The offer's row on the product's page"). A
reduction is announced only for the lowest price everybody can pay now, as the
two price records prove it (``product.pricing.service.lowest_offer_now``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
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
        promotion.pk: OfferOfOnePiece(ProductOfferStanding.TERMS)
        for promotion in rows
    }
    if not product.is_offered:
        return found | {
            promotion.pk: OfferOfOnePiece(ProductOfferStanding.UNAVAILABLE)
            for promotion in reductions
        }
    if not reductions:
        return found
    taken_off = PromotionEngine.single_unit_carts(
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
        if promotion.pk not in taken_off:
            found[promotion.pk] = OfferOfOnePiece(ProductOfferStanding.OUTDONE)
            continue
        price = unit_price.amount - taken_off[promotion.pk]
        prior_price = (
            lowest.prior_price
            if lowest is not None and lowest.price == price
            else None
        )
        found[promotion.pk] = OfferOfOnePiece(
            ProductOfferStanding.PRICE,
            OfferPrice(
                price,
                prior_price,
                product.price_per_unit_at(price, prior_price),
            ),
        )
    return found
