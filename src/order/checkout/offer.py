"""The one product the checkout offers to add to the order.

A "buy X, get Y" promotion of the store whose X is in the cart and whose Y
is a single product the cart lacks (``CartDiscountResult.near_miss``),
with the price adding it to this cart really costs. Nothing is priced
here by a rule of its own: the cart as it would be goes through the
engine, the line pricing and the products total of
``OrderQuoteService.quote``, so the quote asked after the shopper added
the product rises by exactly ``offer_price``.

An offer is only described. Adding the product is the shopper's own
request, never a default they have to undo (Directive 2011/83/EU,
art. 22).
"""

from __future__ import annotations

from dataclasses import dataclass

from djmoney.money import Money

from cart.models import Cart
from core import store_settings
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import CheckoutQuote, threshold_value
from order.checkout.shipping_quote import ShippingQuote
from order.inventory.reservations import StockReservations
from product.models.product import Product
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.results import (
    NEW_LINE_PK,
    NearMissEntry,
    SimulatedLine,
)
from promotion.models import Promotion
from promotion.offers import load_price_reducing_promotions


@dataclass(frozen=True, slots=True)
class CheckoutOffer:
    """One unit of ``product``, offered by ``promotion``.

    ``price`` is what a unit costs this shopper today without the offer:
    markdown, wholesale price and the promotions that need nothing from
    the basket included, so it is never a price nobody pays.
    ``offer_price`` is what the products of the order cost more once it is
    added. Both hold VAT; delivery, the pay-way fee, points and gift cards
    are in neither.
    """

    promotion: Promotion
    product: Product
    price: Money
    offer_price: Money


class CheckoutOfferService:
    @classmethod
    def for_quote(
        cls, cart: Cart, quote: CheckoutQuote, *, user, email: str
    ) -> CheckoutOffer | None:
        """The offer to show beside ``quote``, or ``None``.

        ``cart``, ``user`` and ``email`` are the ones ``quote`` was made
        with. Of several offers the promotion with the lowest priority
        number is shown, the older first among equals; one that fails a
        check gives way to the next.
        """
        if not store_settings.store_setting("CHECKOUT_OFFER_ENABLED"):
            return None
        # A coupon the order is refused for has to go first, and the
        # prices change with it.
        if quote.blocking_coupon is not None:
            return None
        for entry in sorted(
            quote.promotion.near_miss,
            key=lambda entry: (entry.promotion.priority, entry.promotion.pk),
        ):
            if not cls._adds_one_product(entry):
                continue
            if (
                entry.promotion.usage_limit_per_customer is not None
                and user is None
                and not email
            ):
                # The limit cannot be judged yet: the price could be
                # taken back once the email is typed.
                continue
            offer = cls._priced(cart, quote, entry, user=user, email=email)
            if offer is not None:
                return offer
        return None

    @staticmethod
    def _adds_one_product(entry: NearMissEntry) -> bool:
        return len(entry.reward_products) == 1 and entry.remaining_quantity == 1

    @classmethod
    def _priced(
        cls,
        cart: Cart,
        quote: CheckoutQuote,
        entry: NearMissEntry,
        *,
        user,
        email: str,
    ) -> CheckoutOffer | None:
        """The entry's product at its two prices, or ``None`` when adding
        it would not cost less than today, or could not be ordered."""
        [product] = entry.reward_products
        if (
            StockReservations.get_available_stock(
                product.pk, exclude_session_id=str(cart.uuid)
            )
            < 1
        ):
            return None

        unit_price = cart.unit_price_of(product)
        items = [
            *(
                SimulatedLine(
                    line.item_id, line.product, line.quantity, line.unit_price
                )
                for line in quote.lines
            ),
            SimulatedLine(NEW_LINE_PK, product, 1, unit_price),
        ]
        promotion = PromotionEngine.evaluate(
            cart,
            user=user,
            email=email,
            items=items,
            replaceable=quote.replaceable,
        )
        lines = OrderQuoteService.priced_lines(items, promotion)
        # Not the offer's own line alone: adding the product can end an
        # offer that does not combine with this one, or widen another.
        offer_price = (
            threshold_value(
                OrderQuoteService.items_subtotal(lines),
                promotion.discount_total,
            )
            - quote.free_threshold_value
        )
        price = Money(
            unit_price.amount
            - PromotionEngine.single_unit_discount(
                load_price_reducing_promotions(), product, unit_price
            ),
            unit_price.currency,
        )
        if not 0 <= offer_price.amount < price.amount:
            return None

        if quote.shipping_choice is not None and not ShippingQuote.takes_parcel(
            quote.shipping_choice, *ShippingQuote.parcel(lines, promotion)
        ):
            return None
        return CheckoutOffer(entry.promotion, product, price, offer_price)
