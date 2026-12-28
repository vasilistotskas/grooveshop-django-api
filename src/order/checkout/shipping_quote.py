"""What checkout charges for delivery, before an order exists: the parcel, the
kind and carrier a delivery is priced as, the shipping price and the shopper's
distance to free shipping."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from cart.models import Cart
from order.checkout.quote_types import (
    CheckoutQuote,
    FreeShippingProgress,
    QuoteLine,
    ShippingChoice,
    threshold_value,
)
from order.exceptions import (
    PickupPointUnfitError,
    ShippingPriceUnresolvedError,
    ShippingRefusedError,
)
from promotion.engine.benefits import gift_pairs
from promotion.engine.results import CartDiscountResult
from promotion.engine.teasers import teaser_cost
from promotion.enum import BenefitType
from shipping.enum import FreeShippingSource, ShippingKind, ShippingRefusal
from shipping.exceptions import (
    PickupPointUnfit,
    ShippingLivePriceUnresolvedError,
    ShippingParcelTooLargeError,
    ShippingRegionUnavailableError,
    ShippingUnavailableError,
    ShippingWeightExceededError,
)
from shipping.interfaces import get_provider
from shipping.utils import compute_total_weight_grams
lazy from shipping.policy import ShippingPolicy, threshold_of
lazy from shipping.rates import ShippingCharge, ShippingRates

logger = logging.getLogger(__name__)

PROGRESS_PLACES = Decimal("0.0001")
PROGRESS_FULL = Decimal("1.0000")


def _progress_ratio(current: Decimal, target: Decimal) -> Decimal:
    """How far ``current`` is along ``target``, clamped to [0, 1] and
    quantized to four decimal places half-up."""
    if target <= 0:
        return PROGRESS_FULL
    clamped = min(max(current / target, Decimal(0)), Decimal(1))
    return clamped.quantize(PROGRESS_PLACES, rounding=ROUND_HALF_UP)


class ShippingQuote:
    @staticmethod
    def parcel(lines: Iterable[QuoteLine], promotion: CartDiscountResult):
        """What ships and what it weighs: the cart's lines and the gifts
        the promotions add. Gifts ride in the parcel, so they count for
        the weight bracket, the weight cap and the carrier's parcel size.
        """

        parcel_items = (
            *((line.product, line.quantity) for line in lines),
            *gift_pairs(promotion),
        )
        return parcel_items, compute_total_weight_grams(parcel_items)

    @staticmethod
    def delivery_kind(shipping_kind: str | None) -> str:
        """The kind a delivery is, whether or not the request named one.

        An order created without a kind is a home delivery:
        ``Order.shipping_kind``'s own default. Everything that depends
        on the kind reads it here — the price (:meth:`_carrier`), the
        carrier the order is assigned
        (:attr:`CheckoutQuote.shipping_choice`) and the pay ways it
        may use (:meth:`PayWayQuote.offered_pay_ways`) — so none of them can take a
        kind-less order for something else. Judged by no kind at all,
        such an order was priced as a home delivery and took a pay way
        no home delivery is offered.
        """

        return shipping_kind or ShippingKind.HOME_DELIVERY.value

    @staticmethod
    def _carrier(
        shipping_kind: str | None,
        shipping_provider_code: str | None,
        country_id: str | None,
        weight_grams: int | None,
        region_id: str | None,
    ) -> tuple[str, str | None]:
        """The (kind, carrier code) a delivery is priced as.

        A home delivery (:meth:`delivery_kind`) that names no carrier
        takes the active home-delivery carrier for the destination (the
        country and the region's zone). :meth:`OrderQuoteService.quote` resolves it once and
        hands it to the order (:attr:`CheckoutQuote.shipping_choice`), so
        the price charged and the carrier assigned always agree.
        """

        shipping_kind = ShippingQuote.delivery_kind(shipping_kind)
        if (
            not shipping_provider_code
            and shipping_kind == ShippingKind.HOME_DELIVERY.value
        ):
            shipping_provider_code = (
                ShippingRates.resolve_home_delivery_provider(
                    country_id, weight_grams, region_id
                )
            )
        return shipping_kind, shipping_provider_code

    @staticmethod
    def _assert_pickup_point_fits(
        shipping: ShippingChoice, parcel_items: Iterable[tuple[Any, int]]
    ) -> None:
        """Refuse a chosen pickup point that cannot take the cart's parcel
        (``ShippingCarrierInterface.assert_pickup_point_fits``)."""

        if (
            shipping.kind != ShippingKind.PICKUP_POINT
            or not shipping.provider_code
            or not shipping.location
        ):
            return
        try:
            ShippingRates.assert_pickup_point_fits(
                shipping.provider_code,
                dict(shipping.location),
                items=parcel_items,
            )
        except PickupPointUnfit as exc:
            raise PickupPointUnfitError(
                get_provider(shipping.provider_code).location_keys[0],
                str(exc.message),
                exc.code,
            ) from exc

    @classmethod
    def takes_parcel(
        cls,
        shipping: ShippingChoice,
        parcel_items: Iterable[tuple[Any, int]],
        weight_grams: int,
    ) -> bool:
        """Whether the delivery ``shipping`` (as a quote resolved it,
        ``CheckoutQuote.shipping_choice``) would be accepted for this
        parcel: the refusals of :meth:`shipping_cost` and of the chosen
        pickup point, without a price, so no carrier is asked for one."""

        parcel_items = tuple(parcel_items)
        try:
            ShippingRates.assert_available(
                provider_code=shipping.provider_code,
                kind=shipping.kind,
                country_code=shipping.country_id,
                region_id=shipping.region_id,
                weight_grams=weight_grams,
                items=parcel_items,
            )
            cls._assert_pickup_point_fits(shipping, parcel_items)
        except (
            ShippingUnavailableError,
            ShippingWeightExceededError,
            ShippingParcelTooLargeError,
            PickupPointUnfitError,
        ):
            return False
        return True

    @classmethod
    def free_shipping_progress(
        cls,
        cart: Cart,
        promotion_result: CartDiscountResult,
        *,
        country_code: str | None = None,
    ) -> FreeShippingProgress | None:
        """How far ``cart`` is from free shipping, by its cheapest route.

        Decided by the two rules :meth:`shipping_cost` charges with, so
        the line the cart shows cannot promise what checkout will not
        give:

        * a live free-shipping promotion (``promotion_result.
          free_shipping``) waives every carrier's price, and one the
          cart is short of is a teaser in ``promotion_result.near_miss``
          that the engine has already checked would really be granted
          (``PromotionEngine._teaser_holds``: scope, first order, usage
          limits, the wholesale gate). Its distance is the teaser's;
        * a rate's ``free_shipping_threshold`` zeroes that carrier and
          kind once :func:`threshold_value` reaches it. Only rates that
          could take this cart count
          (``ShippingPolicy.free_threshold_rates``: the checkout gate,
          the weight cap, the parcel size).

        The rates are judged for ``country_code``, or for the store's
        first shipping country, the one checkout preselects; a promotion
        holds in every country. Of the routes left, the one that costs
        the shopper least wins, a promotion on a tie since it does not
        depend on the carrier; a units teaser costs what the engine's
        own simulation adds (``promotion.engine.teasers.teaser_cost``).

        A threshold's distance is measured on :func:`threshold_value`,
        the products after discounts, as checkout judges it; a
        promotion's on the products before them, as the engine judges
        its minimum. ``progress`` is how far along the chosen route the
        cart is, clamped to ``[0, 1]`` and quantized to 4 decimal places
        half-up (``1`` once ``free``), computed from the same numbers
        that yield ``remaining_amount`` or ``remaining_quantity``.
        ``None`` when the cart has no route to free shipping at all.
        """

        country = (country_code or "").upper() or (
            ShippingPolicy.initial_country_code()
        )
        if promotion_result.free_shipping:
            return FreeShippingProgress(
                source=FreeShippingSource.PROMOTION,
                country_code=country,
                progress=PROGRESS_FULL,
                free=True,
            )

        cart_items = list(cart.items.all())
        pairs = [
            (item.product, item.quantity) for item in cart_items
        ] + gift_pairs(promotion_result)
        value = threshold_value(
            cart.total_price, promotion_result.discount_total
        ).amount

        # (cost to the shopper, promotion first on a tie, the route)
        routes: list[tuple[Decimal, int, FreeShippingProgress]] = []
        if country is not None:
            rates = ShippingPolicy.free_threshold_rates(
                country,
                weight_grams=compute_total_weight_grams(pairs),
                items=pairs,
            )
            for rate in rates:
                threshold = threshold_of(rate).amount
                if value >= threshold:
                    return FreeShippingProgress(
                        source=FreeShippingSource.THRESHOLD,
                        country_code=country,
                        progress=PROGRESS_FULL,
                        free=True,
                        threshold=threshold,
                    )
                remaining = threshold - value
                routes.append(
                    (
                        remaining,
                        1,
                        FreeShippingProgress(
                            source=FreeShippingSource.THRESHOLD,
                            country_code=country,
                            progress=_progress_ratio(value, threshold),
                            remaining_amount=remaining,
                            threshold=threshold,
                        ),
                    )
                )

        for entry in promotion_result.near_miss:
            promotion = entry.promotion
            if promotion.benefit_type != BenefitType.FREE_SHIPPING:
                continue
            if entry.remaining_amount is not None:
                # ``remaining_amount`` is how far the cart is from it.
                assert promotion.min_subtotal is not None
                threshold = promotion.min_subtotal.amount
                routes.append(
                    (
                        entry.remaining_amount,
                        0,
                        FreeShippingProgress(
                            source=FreeShippingSource.PROMOTION,
                            country_code=country,
                            progress=_progress_ratio(
                                threshold - entry.remaining_amount, threshold
                            ),
                            remaining_amount=entry.remaining_amount,
                            threshold=threshold,
                        ),
                    )
                )
                continue
            if entry.remaining_quantity is None or not promotion.min_quantity:
                continue
            cost = teaser_cost(entry, cart_items, cart=cart)
            if cost is None:
                continue
            min_quantity = promotion.min_quantity
            routes.append(
                (
                    cost,
                    0,
                    FreeShippingProgress(
                        source=FreeShippingSource.PROMOTION,
                        country_code=country,
                        progress=_progress_ratio(
                            Decimal(min_quantity - entry.remaining_quantity),
                            Decimal(min_quantity),
                        ),
                        remaining_quantity=entry.remaining_quantity,
                    ),
                )
            )

        if not routes:
            return None
        return min(routes, key=lambda route: (route[0], route[1]))[2]

    @classmethod
    def shipping_cost(
        cls,
        order_value: Money,
        country_id: str | None = None,
        region_id: str | None = None,
        shipping_provider_code: str | None = None,
        shipping_kind: str | None = None,
        weight_grams: int | None = None,
        *,
        items: Iterable[tuple[Any, int]] | None = None,
        free: bool = False,
        cached_only: bool = False,
    ) -> ShippingCharge:
        """The shipping price for a (provider, kind, country) — or 0 when ``free`` —
        and what made it free (``ShippingCharge.waived_by``).

        ``items`` are the cart's ``(product, quantity)`` pairs, checked
        against the carrier's parcel sizes next to the weight cap.

        ``order_value`` is :func:`threshold_value`, never the gross cart
        total: the free-shipping threshold is judged on the products after
        discounts.

        ``ShippingRate`` is the only source of a shipping price now —
        replaces ``calculate_shipping_cost`` and the generic
        ``CHECKOUT_SHIPPING_PRICE`` / ``FREE_SHIPPING_THRESHOLD``
        fallback it used to fall through to for an unmatched carrier.
        A combination with no active rate is a genuine error, not a
        gap to paper over with a platform-wide flat price.

        ``cached_only`` is the locked quote of order creation: no
        carrier is asked, and a live price that was not resolved first
        (:meth:`OrderQuoteService.resolve_live_shipping`) raises
        ``ShippingPriceUnresolvedError``.

        ``free=True`` is for a free-shipping promotion: the price is
        forced to 0, but availability and the weight cap are STILL
        checked — a promo must never make an unavailable or
        over-weight option orderable just because it charges nothing.

        Raises :class:`~order.exceptions.ShippingRefusedError`, an
        ``InvalidOrderDataError`` that names which refusal it is (never
        the raw ``shipping.exceptions`` types): order creation answers it
        with the field-scoped 400 it gives every other checkout-time
        rejection, and the quote endpoint with the refusal's own code.
        """

        shipping_kind, shipping_provider_code = cls._carrier(
            shipping_kind,
            shipping_provider_code,
            country_id,
            weight_grams,
            region_id,
        )

        try:
            return ShippingRates.quote(
                provider_code=shipping_provider_code,
                kind=shipping_kind,
                country_code=country_id,
                region_id=region_id,
                weight_grams=weight_grams,
                items=items,
                order_value=order_value,
                free=free,
                cached_only=cached_only,
            )
        except ShippingLivePriceUnresolvedError as exc:
            raise ShippingPriceUnresolvedError from exc
        except ShippingRegionUnavailableError as exc:
            # Before ShippingUnavailableError, which it subclasses.
            raise ShippingRefusedError(
                ShippingRefusal.REGION_UNAVAILABLE,
                str(
                    _(
                        "The selected shipping method does not deliver "
                        "to the selected region."
                    )
                ),
            ) from exc
        except ShippingUnavailableError as exc:
            raise ShippingRefusedError(
                ShippingRefusal.UNAVAILABLE,
                str(
                    _(
                        "The selected shipping method is not available "
                        "for the selected country."
                    )
                ),
            ) from exc
        except ShippingParcelTooLargeError as exc:
            raise ShippingRefusedError(
                ShippingRefusal.PARCEL_TOO_LARGE,
                str(
                    _("The cart is too large for the selected shipping method.")
                ),
            ) from exc
        except ShippingWeightExceededError as exc:
            raise ShippingRefusedError(
                ShippingRefusal.WEIGHT_EXCEEDED,
                str(
                    _("The cart is too heavy for the selected shipping method.")
                ),
            ) from exc

    @classmethod
    def shipping_options(
        cls,
        quote: CheckoutQuote,
        *,
        country_id: str,
        region_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Every delivery the store offers to ``country_id``, each at the
        price ``quote``'s cart would be charged for choosing it.

        The rows are ``ShippingRates.available_options``, priced with
        what :meth:`shipping_cost` prices an order with: the cart's
        :func:`threshold_value`, its parcel (gifts included), the region
        and a free-shipping promotion.
        """

        return ShippingRates.available_options(
            country_code=country_id,
            order_value_amount=quote.free_threshold_value.amount,
            currency=quote.currency,
            weight_grams=quote.weight_grams,
            items=quote.parcel_items,
            region_id=region_id,
            free=quote.promotion.free_shipping,
        )
