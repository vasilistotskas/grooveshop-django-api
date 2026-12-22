"""Resuming the unpaid order of a repeated checkout (#694): the order a cart's
identical checkout already made is returned, and its payment link kept."""

import logging
from typing import Any

from b2b.services import B2BPricingService
from core.utils.i18n import active_language_code
from order.checkout.ga4_context import Ga4Context
from order.checkout.google_ads_context import (
    GoogleAdsContext,
    stored_context,
)
from order.checkout.legal_acceptance import (
    LegalAcceptance,
    OrderLegalAcceptanceService,
)
from order.checkout.order_fields import CheckoutOrderFields
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import ExpectedTotal
from order.checkout.resume import checkout_fingerprint, order_to_resume
from order.exceptions import (
    OrderServiceError,
)
from order.inventory.reservations import StockReservations
from order.models.order import (
    Order,
)
from order.payments.cart_clear import UNITS_BROUGHT_KEY
from order.payments.unpaid_orders import (
    payment_undecided,
    unpaid_orders_of_cart,
)
from pay_way.enum.settlement import PaySettlement

logger = logging.getLogger(__name__)


class SameCheckout:
    @classmethod
    def _resume_same_checkout(
        cls,
        cart,
        *,
        user,
        pay_way,
        shipping_address: dict[str, Any],
        loyalty_points_to_redeem: int | None,
        gift_card_codes: list[str] | None,
        meta_context: dict[str, Any] | None,
        ga4_context: Ga4Context | None,
        google_ads_context: GoogleAdsContext | None,
        legal_acceptance: LegalAcceptance,
        expected_total: ExpectedTotal,
        expected_cart_digest: str,
    ) -> Order | None:
        """The cart's unpaid online order when this checkout is the one that
        made it (``order.checkout.resume``), else ``None``.

        A shopper who goes back and orders the same thing again would
        otherwise place a second order holding the same stock, with its own
        payment link. The checkout is compared by its fingerprint, which
        needs its quote: priced here, under the cart lock, only when the
        cart has such an order. A quote that refuses is a changed checkout,
        refused again by the creation that follows, in its own order of
        checks.

        The order takes the repeat's own consent and browser data, language
        and accepted legal texts while nothing was paid: they are the buyer's
        latest. The cart's stock holds are released, since the order has its
        units. What a merge recorded of the lines the order's cart still held
        (``UNITS_BROUGHT_KEY``) is dropped in every payment state.
        """
        if PaySettlement(pay_way.settlement) != PaySettlement.ONLINE:
            return None
        if not unpaid_orders_of_cart(cart, pay_way=pay_way).exists():
            return None

        B2BPricingService.bind_cart(cart, user)
        try:
            quote = OrderQuoteService.quote(
                cart,
                user=user,
                email=shipping_address.get("email") or "",
                pay_way=pay_way,
                shipping=CheckoutOrderFields._shipping_choice(shipping_address),
                loyalty_points=loyalty_points_to_redeem,
                gift_card_codes=gift_card_codes,
                lock=True,
            )
        except OrderServiceError:
            return None
        if (
            expected_total != quote.expected_total
            or expected_cart_digest != quote.cart_digest
        ):
            return None
        order = order_to_resume(
            cart,
            pay_way=pay_way,
            fingerprint=checkout_fingerprint(
                quote,
                pay_way=pay_way,
                shipping_address=shipping_address,
                loyalty_points=loyalty_points_to_redeem,
                gift_card_codes=gift_card_codes,
            ),
        )
        if order is None:
            return None
        if quote.replaceable.ids - {order.pk}:
            # Another order of the cart can still be paid (two carts merged
            # at sign-in): one new order takes the place of them all.
            return None
        StockReservations.reserve_cart_stock(cart, {})
        # The cart holds the order's lines, whatever it brought when it was
        # joined with another: the settlement takes them all.
        snapshot = order.metadata["cart_snapshot"]
        if snapshot.pop(UNITS_BROUGHT_KEY, None) is not None:
            order.save(update_fields=["metadata"])
        if payment_undecided(order):
            meta = CheckoutOrderFields._sanitise_meta_context(meta_context)
            if meta:
                order.metadata["meta"] = meta
            else:
                order.metadata.pop("meta", None)
            if ga4_context:
                order.metadata["ga4"] = dict(ga4_context)
            else:
                order.metadata.pop("ga4", None)
            if google_ads_context:
                order.metadata["google_ads"] = stored_context(
                    google_ads_context
                )
            else:
                order.metadata.pop("google_ads", None)
            order.language_code = active_language_code()
            order.save(update_fields=["metadata", "language_code"])
            OrderLegalAcceptanceService.record(order, legal_acceptance)
        logger.info(
            "Checkout of cart %s resumes its unpaid order %s",
            cart.uuid,
            order.id,
        )
        return order
