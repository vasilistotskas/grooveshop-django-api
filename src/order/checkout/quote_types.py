"""The values a checkout quote is made of: what a cart costs, the delivery and pay
way chosen, and the rule every "free above X" threshold is judged on."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from djmoney.money import Money

from giftcard.services import RedemptionPlan
from product.models.product import Product
from promotion.engine.results import CartDiscountResult, CouponVerdict
from shipping.enum import FreeShippingSource, ShippingKind
from shipping.interfaces import get_provider, is_registered
lazy from order.payments.unpaid_orders import ReplaceableOrders
lazy from product.pricing.per_unit import PricePerUnit
lazy from shipping.rates import ShippingCharge

logger = logging.getLogger(__name__)

# The HMAC key salt of ``OrderQuoteService.cart_digest``: its own, so the
# digest is no other HMAC the ``SECRET_KEY`` signs.
CART_DIGEST_SALT = "order.checkout.quote.cart_digest"


@dataclass(frozen=True, slots=True)
class FreeShippingProgress:
    """How far a cart is from free shipping, by its cheapest route.

    ``free`` once checkout would charge 0 for shipping; otherwise
    exactly one of ``remaining_amount`` (products still missing, in the
    store's currency) and ``remaining_quantity`` (units of the
    promotion's products still missing) is set. ``threshold`` is the
    value the route is reached at — the rate's threshold, or the
    promotion's minimum subtotal — and ``None`` for a units route or a
    promotion that waives shipping outright. ``progress`` is how far the
    cart is along the chosen route, from ``0`` to ``1`` (quantized to 4
    decimal places, ``1`` once ``free``). ``country_code`` is the
    country the rates were judged for.
    """

    source: FreeShippingSource
    country_code: str | None
    progress: Decimal
    free: bool = False
    remaining_amount: Decimal | None = None
    remaining_quantity: int | None = None
    threshold: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ShippingChoice:
    """The delivery a shopper chose: what ``shipping_cost`` prices.

    ``kind`` may be empty: an order placed without one is a home
    delivery, and is priced as one and offered the pay ways of one
    (``ShippingQuote.delivery_kind``). ``provider_code`` may be
    empty for a home delivery, whose carrier checkout resolves.
    """

    kind: str | None
    provider_code: str | None
    country_id: str | None
    region_id: str | None = None
    # The pickup point, as ``(key, value)`` pairs of the carrier's
    # ``location_keys``: what the cart digest covers, never priced.
    location: tuple[tuple[str, str], ...] = ()

    @classmethod
    def of(cls, data: Mapping[str, Any]) -> ShippingChoice:
        """The delivery a request body (snake_case, validated) chose.

        The quote and order creation build it here from the same field
        names, so they read one delivery. The pickup point is the
        carrier's own ``location_keys``: a key of another carrier names
        nothing this order is sent to. A pickup-point delivery has no
        region: it goes to the point, and the order keeps none of the
        buyer's address (``_deliver_to_pickup_point``), so the quote, the
        digest and the order read the same delivery.
        """

        kind = data.get("shipping_kind") or None
        provider_code = data.get("shipping_provider_code") or None
        keys = (
            get_provider(provider_code).location_keys
            if provider_code and is_registered(provider_code)
            else ()
        )
        return cls(
            kind=kind,
            provider_code=provider_code,
            country_id=data.get("country_id") or None,
            region_id=(
                None
                if kind == ShippingKind.PICKUP_POINT
                else data.get("region_id") or None
            ),
            location=tuple(
                (key, str(data[key])) for key in keys if data.get(key)
            ),
        )


@dataclass(frozen=True, slots=True)
class PaymentFee:
    """What a pay way adds to an order.

    ``waived`` when the pay way has a fee and the cart reached its
    free-above threshold; a pay way that simply costs nothing is not
    waived.
    """

    amount: Money
    waived: bool = False


@dataclass(frozen=True, slots=True)
class ExpectedTotal:
    """An order's ``amount_due`` the way a client states it back: whole
    minor units (cents) and the currency, so it is compared exactly."""

    amount: int
    currency: str

    @classmethod
    def of(cls, money: Money) -> ExpectedTotal:
        return cls(
            amount=round(money.amount * 100), currency=str(money.currency)
        )


@dataclass(frozen=True, slots=True)
class BlockedCoupon:
    """An attached coupon order creation refuses the cart for, and why
    (``promotion.enum.CouponRejectionReason``)."""

    code: str
    reason: str


@dataclass(frozen=True, slots=True)
class QuoteLine:
    """One cart line as the quote priced it.

    ``product``, ``quantity``, ``unit_price`` (the price the shopper
    pays per unit, wholesale prices bound) and ``promotion_discount``
    (the promotion money the line carries) are what ``cart_digest``
    covers of it; ``total_price`` is ``quantity`` units at
    ``unit_price``, before promotions.
    """

    item_id: int
    product: Product
    quantity: int
    unit_price: Money
    promotion_discount: Decimal

    @property
    def price_per_unit(self) -> PricePerUnit | None:
        return self.product.price_per_unit_at(self.unit_price.amount)

    @property
    def total_price(self) -> Money:
        return Money(
            self.quantity * self.unit_price.amount, self.unit_price.currency
        )


@dataclass(frozen=True, slots=True)
class OrderCharges:
    """The rows an order is created from: those of a quote whose
    delivery and pay way are both chosen."""

    shipping: ShippingCharge
    payment_fee: PaymentFee
    gift_cards: RedemptionPlan
    amount_due: Money


@dataclass(frozen=True, slots=True)
class CheckoutQuote:
    """What checkout charges for a cart, row by row.

    Built by :meth:`OrderQuoteService.quote` alone. ``shipping`` and
    ``payment_fee`` are ``None`` while the shopper has not chosen
    them, and so are the rows that need both: ``grand_total``,
    ``gift_cards`` (planned against what is left to pay) and
    ``amount_due``. A row is never guessed.

    ``lines`` are the cart's lines the quote priced: ``items_subtotal``
    is their sum, the parcel is weighed from them and ``cart_digest``
    covers them, all from one read of the cart. ``coupons`` is the
    promotions' verdict on each code attached to the cart.

    ``grand_total`` is the products after promotions, plus shipping and
    the pay-way fee. ``amount_due`` is what is left of it after the
    loyalty redemption and the gift cards: the amount the order stores
    and the payment is taken for. ``loyalty_points`` are the points
    ``loyalty_discount`` was priced for, 0 when none are redeemed.
    """

    lines: tuple[QuoteLine, ...]
    items_subtotal: Money
    promotion: CartDiscountResult
    coupons: tuple[CouponVerdict, ...]
    parcel_items: tuple[tuple[Any, int], ...]
    weight_grams: int
    shipping: ShippingCharge | None
    payment_fee: PaymentFee | None
    loyalty_points: int
    loyalty_discount: Money
    gift_cards: RedemptionPlan | None
    grand_total: Money | None
    amount_due: Money | None
    cart_digest: str | None
    #: The delivery as it was priced: its kind normalised and, for a home
    #: delivery that named none, the carrier checkout resolved. Order
    #: creation assigns this carrier, never a second resolution.
    shipping_choice: ShippingChoice | None
    #: The cart's unpaid orders the quote was priced without: an order made
    #: of it replaces exactly these (``supersede.orders_to_replace``).
    replaceable: ReplaceableOrders

    @property
    def currency(self) -> str:
        return str(self.items_subtotal.currency)

    @property
    def discount_total(self) -> Money:
        return self.promotion.discount_total

    @property
    def free_threshold_value(self) -> Money:
        return threshold_value(self.items_subtotal, self.discount_total)

    @property
    def gift_card_amount(self) -> Money | None:
        return None if self.gift_cards is None else self.gift_cards.amount

    @property
    def blocking_coupon(self) -> BlockedCoupon | None:
        """The attached coupon order creation refuses this cart for, if
        any: its discount is not in the quote, and no order is created
        until the code is removed."""
        blocking = self.promotion.blocking_rejections
        return BlockedCoupon(*blocking[0]) if blocking else None

    def charges(self) -> OrderCharges:
        """The rows of a quote with nothing left to choose. A caller
        that gave ``quote`` both a delivery and a pay way reads them
        here; for any other quote it is a programming error."""
        if (
            self.shipping is None
            or self.payment_fee is None
            or self.gift_cards is None
            or self.amount_due is None
        ):
            raise ValueError(
                "a quote without a delivery and a pay way has no charges"
            )
        return OrderCharges(
            shipping=self.shipping,
            payment_fee=self.payment_fee,
            gift_cards=self.gift_cards,
            amount_due=self.amount_due,
        )

    @property
    def expected_total(self) -> ExpectedTotal | None:
        """``amount_due`` as order creation compares it."""
        if self.amount_due is None:
            return None
        return ExpectedTotal.of(self.amount_due)


def threshold_value(cart_total: Money, discount_total: Money) -> Money:
    """The value every "free above X" rule is judged on: the products
    after promotion and coupon discounts, excluding shipping and the
    pay-way fee.

    Free shipping (``ShippingRate.free_shipping_threshold``) and a free
    payment fee (``PayWay.free_threshold``) both compare against THIS,
    so "free above 40" means the same thing to the shopper for each
    and the cart preview and order creation cannot disagree. Every
    caller of :meth:`ShippingQuote.shipping_cost` and
    :meth:`PayWayQuote.calculate_payment_method_fee` takes it from here. Loyalty
    points and gift cards are payment, not discounts, and do not move
    it.
    """
    return Money(
        max(cart_total.amount - discount_total.amount, Decimal(0)),
        cart_total.currency,
    )
