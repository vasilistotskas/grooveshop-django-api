"""What checkout charges for a cart, before an order exists.

The value every "free above X" rule is judged on (``threshold_value``),
the shopper's distance to free shipping, the shipping price, the
pay-way fee, and the total they add up to (``quote``). Order creation,
``POST /cart/quote`` and the cart serializer all take these from
``OrderQuoteService``, so the cart preview, the quote and the order
cannot disagree.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterable
from dataclasses import replace
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.crypto import salted_hmac
from djmoney.money import Money

from b2b.services import B2BService
from cart.models import Cart, CartItem
from giftcard.services import GiftCardError, GiftCardService, RedemptionPlan
from loyalty.services import LoyaltyService
from order.checkout import quote_types
from order.checkout.pay_way_quote import PayWayQuote
from order.checkout.quote_types import (
    CART_DIGEST_SALT,
    CheckoutQuote,
    PaymentFee,
    QuoteLine,
    ShippingChoice,
)
from order.checkout.shipping_quote import ShippingQuote
from order.exceptions import (
    InvalidCouponError,
    InvalidGiftCardError,
    LoyaltyRedemptionError,
)
from order.payments.unpaid_orders import ReplaceableOrders
from promotion.engine.evaluation import PromotionEngine
from promotion.engine.results import CartDiscountResult, SimulatedLine
lazy from pay_way.models import PayWay
lazy from shipping.rates import ShippingRates

logger = logging.getLogger(__name__)


class OrderQuoteService:
    @classmethod
    def quote(
        cls,
        cart: Cart,
        *,
        user,
        email: str = "",
        pay_way: PayWay | None = None,
        shipping: ShippingChoice | None = None,
        loyalty_points: int | None = None,
        gift_card_codes: list[str] | None = None,
        lock: bool = False,
    ) -> CheckoutQuote:
        """What checkout charges for ``cart`` with these choices.

        The one computation of the total: ``POST /cart/quote`` and
        order creation call it, so a rule added here reaches both. ``cart`` carries its
        wholesale prices already (``B2BPricingService.bind_cart``).

        ``shipping`` and ``pay_way`` are ``None`` while the shopper
        has not chosen; see :class:`CheckoutQuote` for what that leaves
        unset. ``user`` is whose prices, promotions and points apply:
        loyalty points asked for without one are not redeemed.

        ``lock=True`` is order creation, inside its transaction: the
        promotions, the customer's points and the gift cards are locked
        until commit, so what is quoted is what gets redeemed, and a
        refused coupon raises ``InvalidCouponError`` (an order must not
        be created without a discount the shopper was shown). Without
        it nothing is locked and a refused coupon is reported on the
        quote (``blocking_coupon``).

        Raises ``InvalidOrderDataError`` for a delivery that cannot be
        priced (field-scoped, see :meth:`ShippingQuote.shipping_cost`),
        ``LoyaltyRedemptionError`` and ``InvalidGiftCardError``.
        """

        # One read of the lines: the promotions are evaluated over the
        # lines the quote prices, digests and returns.
        items = tuple(cart.get_items())
        # The unpaid orders of the cart an order made of this quote would
        # replace: what they used and hold is the cart's to use.
        replaceable = ReplaceableOrders(cart)
        promotion = PromotionEngine.evaluate(
            cart,
            user=user,
            email=email,
            lock=lock,
            items=items,
            replaceable=replaceable,
        )
        if lock:
            blocking = promotion.blocking_rejections
            if blocking:
                code, reason = blocking[0]
                raise InvalidCouponError(code=code, reason=reason)

        lines = cls.priced_lines(items, promotion)
        items_subtotal = cls.items_subtotal(lines)
        currency = items_subtotal.currency
        parcel_items, weight_grams = ShippingQuote.parcel(lines, promotion)
        threshold_value = quote_types.threshold_value(
            items_subtotal, promotion.discount_total
        )

        shipping_charge = None
        if shipping is not None:
            # One carrier for the whole quote, resolved once: priced,
            # digested and assigned to the order (``shipping_choice``), so
            # a zone or rate edit committing during the request cannot
            # price one carrier and assign another.
            kind, carrier = ShippingQuote._carrier(
                shipping.kind,
                shipping.provider_code,
                shipping.country_id,
                weight_grams,
                shipping.region_id,
            )
            shipping = replace(shipping, kind=kind, provider_code=carrier)
            shipping_charge = ShippingQuote.shipping_cost(
                order_value=threshold_value,
                country_id=shipping.country_id,
                region_id=shipping.region_id,
                shipping_provider_code=shipping.provider_code,
                shipping_kind=shipping.kind,
                weight_grams=weight_grams,
                items=parcel_items,
                free=promotion.free_shipping,
                # Rows are locked: the carrier is not asked. Its live
                # price was resolved before (``resolve_live_shipping``).
                cached_only=lock,
            )
            ShippingQuote._assert_pickup_point_fits(shipping, parcel_items)
        payment_fee = None
        if pay_way is not None:
            payment_fee = PaymentFee(
                amount=PayWayQuote.calculate_payment_method_fee(
                    pay_way, threshold_value
                ),
                waived=PayWayQuote._fee_waived(pay_way, threshold_value),
            )

        # Wholesale carts sit outside the loyalty program unless the
        # merchant opts in. Dropped here, before any total, so the
        # quote, the order and ``redeem_points`` agree.
        if B2BService.suppresses_loyalty(cart):
            loyalty_points = 0
        loyalty_points = cls._redeemable_points(user, loyalty_points)
        # Points pay for goods, never for shipping or a fee: the most
        # they take off is what the goods cost after the promotions
        # (``threshold_value``). ``redeem_points`` at order creation is
        # given the same cap.
        loyalty_discount = Money(
            cls._loyalty_discount(
                user,
                loyalty_points,
                currency,
                max_discount=threshold_value.amount,
                without=replaceable.ids if loyalty_points else (),
                lock=lock,
            ),
            currency,
        )

        # Once a delivery is chosen: what the order is made of. The pay
        # way is not part of it; its fee is in ``expected_total``.
        cart_digest = (
            cls.cart_digest(
                lines,
                promotion,
                shipping=shipping,
                weight_grams=weight_grams,
            )
            if shipping is not None
            else None
        )
        grand_total = amount_due = gift_cards = None
        if shipping_charge is not None and payment_fee is not None:
            grand_total = Money(
                threshold_value.amount
                + shipping_charge.price.amount
                + payment_fee.amount.amount,
                currency,
            )
            # Loyalty is a discount; gift cards are payment and settle
            # last, against what is still due.
            due = Money(
                max(grand_total.amount - loyalty_discount.amount, Decimal(0)),
                currency,
            )
            gift_cards = cls._gift_card_plan(
                gift_card_codes,
                due,
                # Under lock with no code too: the cards of the orders
                # replaced are locked with the ones asked for.
                without=replaceable.ids if gift_card_codes or lock else (),
                lock=lock,
            )
            amount_due = Money(due.amount - gift_cards.amount.amount, currency)

        return CheckoutQuote(
            lines=lines,
            items_subtotal=items_subtotal,
            promotion=promotion,
            # The codes the promotions were evaluated with, never a
            # second read: a coupon swapped meanwhile would be reported
            # with the other's discount.
            coupons=promotion.coupon_verdicts(promotion.codes),
            parcel_items=parcel_items,
            weight_grams=weight_grams,
            shipping=shipping_charge,
            payment_fee=payment_fee,
            loyalty_points=loyalty_points,
            loyalty_discount=loyalty_discount,
            gift_cards=gift_cards,
            grand_total=grand_total,
            amount_due=amount_due,
            cart_digest=cart_digest,
            shipping_choice=shipping,
            replaceable=replaceable,
        )

    @staticmethod
    def priced_lines(
        items: Iterable[CartItem | SimulatedLine],
        promotion: CartDiscountResult,
    ) -> tuple[QuoteLine, ...]:
        """The cart's lines (``items``, one read of the cart) at the
        prices checkout charges, each with the promotion money
        ``promotion``, evaluated over those same lines, puts on it."""
        line_discounts = promotion.line_discounts
        return tuple(
            QuoteLine(
                item_id=item.pk,
                product=item.product,
                quantity=item.quantity,
                unit_price=item.final_price,
                promotion_discount=line_discounts.get(item.pk, Decimal(0)),
            )
            for item in items
        )

    @staticmethod
    def items_subtotal(lines: Iterable[QuoteLine]) -> Money:
        """What ``lines`` cost at the prices checkout charges, before any
        promotion: the products value :func:`threshold_value` starts
        from."""
        return Money(
            sum((line.total_price.amount for line in lines), Decimal(0)),
            settings.DEFAULT_CURRENCY,
        )

    @staticmethod
    def cart_digest(
        lines: Iterable[QuoteLine],
        promotion: CartDiscountResult,
        *,
        shipping: ShippingChoice,
        weight_grams: int,
    ) -> str:
        """What an order of these ``lines`` is made of, as one opaque value.

        Each line (product, quantity, unit price as priced, the promotion
        money it carries), the promotions that apply with their codes,
        amounts and gifts, the delivery (kind, the carrier that takes it,
        as :meth:`ShippingQuote._carrier` resolves one a home delivery does not name,
        country, region, pickup point). Two quotes of the same order give
        the same digest, and an order whose contents changed since its
        quote gives another even when its total did not (a line swapped
        for one at the same price). It is a check of contents: it holds no
        pay way (an agent may name it only at completion), no shipping
        charge, fee, loyalty or gift-card amount; ``expectedTotal`` holds
        what is paid and for what.

        An HMAC over a canonical form, keyed by the ``SECRET_KEY``: it
        reveals nothing of the cart, and no client can compute it.
        """
        canonical_lines = sorted(
            [
                line.product.pk,
                line.quantity,
                str(line.unit_price.amount),
                str(line.promotion_discount),
            ]
            for line in lines
        )
        promotions = sorted(
            [
                entry.promotion.id,
                entry.code.id if entry.code else 0,
                str(entry.amount.amount),
            ]
            for entry in promotion.applied
        ) + sorted(
            [promo.id, code.id if code else 0]
            for promo, code in promotion.non_monetary
        )
        gifts = sorted(
            [gift.promotion.id, gift.product.id, gift.quantity]
            for gift in promotion.gift_items
        )
        kind, carrier = ShippingQuote._carrier(
            shipping.kind,
            shipping.provider_code,
            shipping.country_id,
            weight_grams,
            shipping.region_id,
        )
        delivery = [
            kind,
            carrier or "",
            shipping.country_id or "",
            shipping.region_id or "",
            sorted(shipping.location),
        ]
        canonical = json.dumps(
            {
                "lines": canonical_lines,
                "promotions": promotions,
                "gifts": gifts,
                "delivery": delivery,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        return salted_hmac(
            CART_DIGEST_SALT, canonical, algorithm="sha256"
        ).hexdigest()

    @classmethod
    def resolve_live_shipping(
        cls, cart: Cart, *, user, email: str = "", shipping: ShippingChoice
    ) -> None:
        """Have the carrier's live price for this checkout resolved now.

        Order creation calls it BEFORE it locks anything. A carrier call
        can take seconds (ACS: a 15 s timeout), and under the locks of
        ``quote(lock=True)`` every checkout that shares the cart, a
        promotion, the customer or a gift card would wait behind it. So
        the price is asked for here, with nothing locked, and the answer
        is cached by the carrier's adapter; the locked quote then prices
        with ``cached_only`` and never reaches the carrier.

        It resolves the price of the parcel the locked quote will weigh
        (the gifts of an unlocked promotion evaluation included), whether
        or not a threshold or a promotion ends up waiving it.
        """

        items = tuple(cart.get_items())
        promotion = PromotionEngine.evaluate(
            cart, user=user, email=email, items=items
        )
        _parcel_items, weight_grams = ShippingQuote.parcel(
            cls.priced_lines(items, promotion), promotion
        )
        kind, provider_code = ShippingQuote._carrier(
            shipping.kind,
            shipping.provider_code,
            shipping.country_id,
            weight_grams,
            shipping.region_id,
        )
        ShippingRates.resolve_live_price(
            provider_code=provider_code,
            kind=kind,
            country_code=shipping.country_id,
            region_id=shipping.region_id,
            weight_grams=weight_grams,
        )

    @staticmethod
    def _redeemable_points(user, loyalty_points: int | None) -> int:
        """The points a redemption is priced for: none without a
        signed-in customer to take them from."""
        if (
            not loyalty_points
            or loyalty_points <= 0
            or user is None
            or not getattr(user, "is_authenticated", False)
        ):
            return 0
        return loyalty_points

    @staticmethod
    def _loyalty_discount(
        user,
        loyalty_points: int,
        currency,
        *,
        max_discount: Decimal,
        without: Collection[int],
        lock: bool,
    ) -> Decimal:
        """Price the redemption with the math ``redeem_points`` runs.

        Under ``lock`` the customer's row stays locked until commit, so
        the later ``redeem_points`` of the same transaction cannot find
        a different balance. A redemption that cannot be honoured is an
        error, never dropped: the shopper was shown the discount.
        """
        if not loyalty_points:
            return Decimal(0)

        try:
            return LoyaltyService.preview_redemption(
                user,
                loyalty_points,
                str(currency),
                max_discount,
                without=without,
                lock=lock,
            )
        except ValidationError as exc:
            raise LoyaltyRedemptionError(
                getattr(exc, "message", None)
                or "; ".join(str(msg) for msg in getattr(exc, "messages", [])),
                code=getattr(exc, "code", None),
            ) from exc

    @staticmethod
    def _gift_card_plan(
        gift_card_codes: list[str] | None,
        amount_due: Money,
        *,
        without: Collection[int],
        lock: bool,
    ) -> RedemptionPlan:
        """What the cards settle of ``amount_due``. Under ``lock`` the
        card rows, and those of the orders ``without``, stay locked until
        commit, so the plan quoted is the plan
        ``GiftCardService.record_plan`` writes."""

        try:
            return GiftCardService.plan_redemption(
                gift_card_codes or [], amount_due, without=without, lock=lock
            )
        except GiftCardError as exc:
            raise InvalidGiftCardError(
                reason=exc.reason, message=str(exc.message)
            ) from exc
