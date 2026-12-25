"""What one promotion is worth on a cart, and the gift a FREE_GIFT
promotion hands over."""

from __future__ import annotations

import logging
from decimal import Decimal

from promotion.engine.bxgy import bxgy_wants
from promotion.engine.lines import LineClaim
from promotion.engine.results import (
    CartDiscountResult,
    GiftEntitlement,
    percent_of,
    quantize,
)
from promotion.engine.scope import matching_items
from promotion.enum import BenefitType, TargetScope
from promotion.models import Promotion
lazy from order.payments.unpaid_orders import ReplaceableOrders
lazy from product.models.product import Product

logger = logging.getLogger(__name__)


def claim_for(promotion: Promotion, cart_items) -> LineClaim:
    """What a monetary promotion would take off each line it covers.

    A percentage is worked out for one unit and rounded to the cent, so a
    line costs its quantity times the price the product page shows. A fixed
    amount can fall on any part of the lines it covers, up to its value.
    """
    limit: Decimal | None = None
    if promotion.benefit_type == BenefitType.BXGY:
        wants = bxgy_wants(promotion, cart_items)
    else:
        items = matching_items(promotion, cart_items)
        if promotion.benefit_type == BenefitType.PERCENTAGE:
            wants = {
                item.pk: item.quantity
                * percent_of(item.final_price.amount, promotion.benefit_value)
                for item in items
            }
        else:  # FIXED_AMOUNT
            wants = {item.pk: item.total_price.amount for item in items}
            limit = quantize(promotion.benefit_value)
    if promotion.max_discount_amount:
        ceiling = quantize(promotion.max_discount_amount.amount)
        limit = ceiling if limit is None else min(limit, ceiling)
    return LineClaim(
        wants={line: amount for line, amount in wants.items() if amount > 0},
        limit=limit,
        combines=promotion.stackable,
        # A buy-X-get-Y lands on the units it gives away, whatever it covers.
        whole_order=(
            promotion.target_scope == TargetScope.ORDER
            and promotion.benefit_type != BenefitType.BXGY
        ),
    )


def gift_entitlement(
    promotion: Promotion, *, replaceable: ReplaceableOrders
) -> GiftEntitlement | None:
    """FREE_GIFT reward: the (single) configured gift product.

    Chosen in memory from the prefetched rows. ``collect_candidates``
    prefetches ``get_products``, and a FILTERED related-manager query
    does not use that cache — ``.filter(active=True)`` builds a new
    queryset and always hits the database, so every eligible
    FREE_GIFT promotion cost one more query, which is the exact
    defect this change set removes elsewhere in the same file.
    ``min`` over the cached rows reproduces
    ``.active().order_by("pk").first()`` exactly: lowest
    pk among the products that can be bought, or None.

    A gift without the stock to hand over is no entitlement: order
    creation would skip it (``CheckoutOrderFields._inject_promotion_gifts``), so the
    cart, the product page and the coupon picker must not promise
    it either. The gift an unpaid order of the cart holds comes back when
    the next order replaces it (*replaceable*), so it counts as in stock.
    """
    quantity = promotion.get_quantity or 1
    buyable = [p for p in promotion.get_products.all() if p.is_purchasable]
    if not buyable:
        logger.warning(
            "FREE_GIFT promotion %s has no active gift product "
            "configured — skipping",
            promotion.pk,
        )
        return None
    # Sold out is a normal state, not a misconfiguration: the offer
    # simply pauses until the gift is restocked, so nothing is logged
    # (this runs on every cart read).
    gift_product = min(
        (
            p
            for p in buyable
            if p.stock >= quantity
            or p.stock + replaceable.units.get(p.pk, 0) >= quantity
        ),
        key=lambda p: p.pk,
        default=None,
    )
    if gift_product is None:
        return None
    return GiftEntitlement(promotion, gift_product, quantity)


def gift_pairs(result: CartDiscountResult) -> list[tuple[Product, int]]:
    """``(product, quantity)`` of the entitled gifts, as cart lines.

    Gifts become physical order lines (``CheckoutOrderFields._inject_promotion_gifts``),
    so everything that sizes the parcel counts them with the cart:
    the weight bracket ACS quotes, the weight cap, and the carrier's
    parcel size. Add these to the cart's own pairs on every surface
    that prices or sizes shipping (the quote, order creation, the
    shipment row, the options). The engine already
    leaves out a gift that is out of stock; one that loses a later
    stock race only makes the parcel look bigger, which is safe.
    """
    return [(gift.product, gift.quantity) for gift in result.gift_items]
