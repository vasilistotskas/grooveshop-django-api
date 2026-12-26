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
lazy from product.pricing.per_unit import PricePerUnit

# How many offers are priced before the checkout shows none. Pricing one runs
# the engine twice, on every quote.
MAX_OFFERS_PRICED = 3


@dataclass(frozen=True, slots=True)
class CheckoutOffer:
    """One unit of ``product``, offered by ``promotion``.

    ``price`` is what this shopper would pay today for one unit alone in a
    cart: markdown, wholesale price and every automatic promotion such a
    cart gets taken off, so it is never a price nobody pays.
    ``offer_price`` is what the products of the order cost more once it is
    added. Both hold VAT; delivery, the pay-way fee, points and gift cards
    are in neither.
    """

    promotion: Promotion
    product: Product
    price: Money
    offer_price: Money

    @property
    def price_per_unit(self) -> PricePerUnit | None:
        return self.product.price_per_unit_at(
            self.offer_price.amount, self.price.amount
        )


class CheckoutOfferService:
    @classmethod
    def for_quote(
        cls, cart: Cart, quote: CheckoutQuote, *, user, email: str
    ) -> CheckoutOffer | None:
        """The offer to show beside ``quote``, or ``None``.

        ``cart``, ``user`` and ``email`` are the ones ``quote`` was made
        with. Of several offers the promotion with the lowest priority
        number is shown, the older first among equals; one that fails a
        check gives way to the next, up to ``MAX_OFFERS_PRICED`` priced.
        """
        if not store_settings.store_setting("CHECKOUT_OFFER_ENABLED"):
            return None
        # A coupon the order is refused for has to go first, and the
        # prices change with it.
        if quote.blocking_coupon is not None:
            return None
        entries = sorted(
            (
                entry
                for entry in quote.promotion.near_miss
                if cls._adds_one_product(entry)
                and cls._limit_can_be_judged(entry, user=user, email=email)
            ),
            key=lambda entry: (entry.promotion.priority, entry.promotion.pk),
        )
        if not entries:
            return None
        stock = StockReservations.get_available_stocks(
            {entry.reward_products[0].pk for entry in entries},
            exclude_session_id=str(cart.uuid),
        )
        in_stock = [
            entry
            for entry in entries
            if stock.get(entry.reward_products[0].pk, 0) >= 1
        ]
        for entry in in_stock[:MAX_OFFERS_PRICED]:
            offer = cls._priced(cart, quote, entry, user=user, email=email)
            if offer is not None:
                return offer
        return None

    @staticmethod
    def _limit_can_be_judged(entry: NearMissEntry, *, user, email: str) -> bool:
        """A limit per customer needs to know the customer: a price shown
        before the email is typed could be taken back by it."""
        return (
            entry.promotion.usage_limit_per_customer is None
            or user is not None
            or bool(email)
        )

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
        # A coupon idle now can start to block with the product in the cart
        # (one for two units of it): the order would be refused.
        if promotion.blocking_rejections:
            return None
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
        price = threshold_value(
            unit_price,
            PromotionEngine.evaluate_single_unit(
                product,
                unit_price,
                user=user,
                email=email,
                replaceable=quote.replaceable,
            ).discount_total,
        )
        if not 0 <= offer_price.amount < price.amount:
            return None

        if quote.shipping_choice is not None and not ShippingQuote.takes_parcel(
            quote.shipping_choice, *ShippingQuote.parcel(lines, promotion)
        ):
            return None
        return CheckoutOffer(entry.promotion, product, price, offer_price)
