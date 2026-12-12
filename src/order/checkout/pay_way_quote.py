"""The pay ways a shopper is offered for a delivery, and the fee each one charges."""

from __future__ import annotations

import logging
from typing import Any

from djmoney.money import Money

from order.checkout.quote_types import CheckoutQuote, ShippingChoice
from order.checkout.shipping_quote import ShippingQuote
from order.exceptions import (
    PayWayNotFoundError,
    PayWayUnavailableError,
)
from pay_way.services import PayWayService
lazy from pay_way.models import PayWay

logger = logging.getLogger(__name__)


class PayWayQuote:
    @classmethod
    def calculate_payment_method_fee(
        cls,
        pay_way,
        order_value: Money,
    ) -> Money:
        """
        Calculate payment method fee based on PayWay configuration.

        Args:
            pay_way: PayWay instance
            order_value: :func:`threshold_value`, the products after
                discounts (never including shipping or this fee)

        Returns:
            Money: Payment method fee (0 if free threshold is met)

        Example:
            >>> pay_way = PayWay.objects.get(id=1)
            >>> order_value = Money(45.00, 'EUR')
            >>> fee = PayWayQuote.calculate_payment_method_fee(
            ...     pay_way, order_value
            ... )
            >>> # Returns Money(3.50, 'EUR') if pay_way.cost = 3.50 and threshold not met
        """
        if (
            not pay_way
            or not pay_way.cost
            or cls._fee_waived(pay_way, order_value)
        ):
            return Money(0, order_value.currency)

        # Same currency only. Re-labelling would turn a fee configured
        # in one currency into the same NUMBER in another — charging a
        # different sum rather than converting it.
        if pay_way.cost.currency != order_value.currency:
            logger.error(
                "Pay-way %s fee is in %s but the order is in %s — charging "
                "no fee rather than re-labelling the amount",
                pay_way.pk,
                pay_way.cost.currency,
                order_value.currency,
            )
            return Money(0, order_value.currency)

        return Money(pay_way.cost.amount, order_value.currency)

    @staticmethod
    def _fee_waived(pay_way, order_value: Money) -> bool:
        """Whether ``order_value`` reaches the free-above threshold of a
        pay way that has a fee."""
        # Same currency only, as the fee itself: a threshold in another
        # currency is another sum, not this number.
        return bool(
            pay_way.cost
            and pay_way.free_threshold
            and pay_way.free_threshold.amount > 0
            and pay_way.free_threshold.currency == order_value.currency
            and order_value.amount >= pay_way.free_threshold.amount
        )

    @classmethod
    def pay_way_options(
        cls, quote: CheckoutQuote, shipping: ShippingChoice | None
    ) -> list[dict[str, Any]]:
        """Every pay way a shopper is offered for ``shipping`` (all of
        them while no delivery is chosen), each with the fee ``quote``'s
        cart would be charged for choosing it."""
        value = quote.free_threshold_value
        return [
            {
                "id": pay_way.pk,
                "key": pay_way.key,
                "fee": cls.calculate_payment_method_fee(pay_way, value).amount,
                "waived": cls._fee_waived(pay_way, value),
            }
            for pay_way in cls.offered_pay_ways(shipping).order_by(
                "sort_order", "id"
            )
        ]

    @classmethod
    def offered_pay_way(
        cls, pay_way_id: int, shipping: ShippingChoice | None
    ) -> PayWay:
        """The pay way ``pay_way_id`` if the quote offers it for
        ``shipping`` (:meth:`offered_pay_ways`, the one rule behind the
        quote's ``payWays``, the pay way a quote accepts and the one an
        order is created with), so a call is accepted exactly when the
        shopper was shown the pay way.

        Raises :class:`PayWayNotFoundError` for an id that names no pay
        way and :class:`PayWayUnavailableError` for one that is switched
        off, has no credentials, or is excluded for the delivery. Neither
        is an :class:`InvalidOrderDataError`: order creation answers that
        class as ``invalid_order_data``, and each caller words these two
        in its own response.
        """
        pay_way = PayWay.objects.filter(id=pay_way_id).first()
        if pay_way is None:
            # A client naming an id that does not exist: answered as a
            # refusal, never logged as a server error.
            raise PayWayNotFoundError(pay_way_id)
        if not cls.offered_pay_ways(shipping).filter(id=pay_way.id).exists():
            # Logged so "why can't the customer place this order?" is
            # answerable: the pay way is switched off, its provider has
            # no credentials, or the delivery excludes it.
            logger.info(
                "Pay way refused: pay_way=%s (provider=%s, active=%s) not "
                "offered for shipping_provider_code=%s shipping_kind=%s",
                pay_way.id,
                pay_way.provider_code,
                pay_way.active,
                shipping.provider_code if shipping else None,
                shipping.kind if shipping else None,
            )
            raise PayWayUnavailableError(pay_way.id)
        return pay_way

    @staticmethod
    def offered_pay_ways(shipping: ShippingChoice | None):
        """The pay ways a shopper is offered for ``shipping``: active,
        through a provider the store can charge with, and not excluded
        for the chosen delivery (all of the first two while none is
        chosen). The one rule behind the list a quote returns and the
        pay way a quote or order creation accepts, so
        a selection is accepted exactly when it is listed.

        A delivery without a kind is judged as what it is priced as, a
        home delivery (:meth:`ShippingQuote.delivery_kind`)."""

        offered = PayWayService.shopper_facing(PayWay.objects.all())
        if shipping is None:
            return offered
        return PayWayService.filter_for_shipping(
            offered,
            provider_code=shipping.provider_code,
            shipping_kind=ShippingQuote.delivery_kind(shipping.kind),
            country_code=shipping.country_id,
        )
