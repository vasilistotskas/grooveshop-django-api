"""What an order is seeded with before it is saved: the carrier, the delivery estimate,
the language, the sanitised ad-attribution context, the promotion gifts and the
per-line discounts."""

import logging
from typing import Any, ClassVar

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from core.utils.i18n import active_language_code
from order.checkout.discounts import (
    add_line_discounts,
    spread_by_remaining_value,
)
from order.checkout.quote_types import CheckoutQuote, ShippingChoice
from order.exceptions import (
    InvalidOrderDataError,
)
from order.inventory.stock import StockManager
from order.models.item import OrderItem
from shipping.delivery import configured_cutoff, estimated_delivery
from shipping.models import ShippingProvider
from shipping.zones import destination_rates

logger = logging.getLogger(__name__)


def log_price_drift_if_needed(cart_item, current_price) -> None:
    """Emit a warning when the live product price differs from the price the
    customer saw at add-to-cart time.

    This is observability only — we still charge the live price. Operators can
    monitor warnings to detect runaway price changes between add-to-cart and
    checkout, then decide whether to enforce price-match (block checkout when
    drift exceeds a threshold) or warn-and-confirm (UX hop) as a follow-up.
    """
    frozen = getattr(cart_item, "price_at_add", None)
    if frozen is None or current_price is None:
        return
    try:
        if (
            frozen.amount == current_price.amount
            and frozen.currency == current_price.currency
        ):
            return
    except AttributeError, TypeError:
        return
    logger.warning(
        "Cart price drift at checkout: cart_item=%s product=%s "
        "price_at_add=%s charged=%s (raw price_at_add=%r charged=%r delta=%s)",
        getattr(cart_item, "id", "?"),
        getattr(getattr(cart_item, "product", None), "id", "?"),
        frozen,
        current_price,
        frozen.amount,
        current_price.amount,
        current_price.amount - frozen.amount,
    )


class CheckoutOrderFields:
    @staticmethod
    def _shipping_choice(shipping_address: dict[str, Any]) -> ShippingChoice:
        return ShippingChoice.of(shipping_address)

    @classmethod
    def _inject_promotion_gifts(cls, order, promo_result, target_currency):
        """Add FREE_GIFT entitlements as zero-price order lines.

        Stock is decremented directly (gifts never went through the
        reservation flow). An out-of-stock gift is SKIPPED, never a
        checkout blocker — the paid goods must not be held hostage by
        a promotional freebie; the skip is recorded for ops.
        """
        if not promo_result.gift_items:
            return

        skipped = []
        for gift in promo_result.gift_items:
            try:
                StockManager.decrement_stock(
                    product_id=gift.product.id,
                    quantity=gift.quantity,
                    order_id=order.id,
                    reason="promotion_gift",
                    # Same rule as the paid-line shortfall below (G0284):
                    # a free gift must not be taken out of stock another
                    # session is actively holding.
                    respect_reservations=True,
                )
            except Exception as exc:
                logger.warning(
                    "Promotion gift %s x%s skipped for order %s "
                    "(stock decrement failed: %s)",
                    gift.product.id,
                    gift.quantity,
                    order.id,
                    exc,
                )
                skipped.append(gift.product.id)
                continue
            OrderItem.objects.create(
                order=order,
                product=gift.product,
                quantity=gift.quantity,
                price=Money(0, target_currency),
                vat_rate=gift.product.vat_percent,
            )
        if skipped:
            order.metadata["promotion_gifts_skipped"] = skipped

    @classmethod
    def _snapshot_line_discounts(
        cls, order_items: dict[int, OrderItem], promo_result, loyalty_discount
    ) -> None:
        """Freeze where the order's discounts landed on its lines.

        Each promotion's money goes to the lines the engine says it
        covers (``CartDiscountResult.line_discounts``, keyed by cart item
        pk); the loyalty redemption is order-wide and is spread over the
        value that is left on every line. The invoice and the myDATA
        payload read these snapshots (``order.checkout.discounts``), so a coupon
        for one category can never lower the taxable value of a line of
        another. The gift-card amount is payment and is not allocated.
        """
        line_discounts = promo_result.line_discounts
        if line_discounts.keys() - order_items.keys():
            raise InvalidOrderDataError(
                str(
                    _(
                        "A promotion discounts a cart line that is not "
                        "part of the order."
                    )
                )
            )
        lines = list(order_items.values())
        add_line_discounts(
            lines,
            {
                order_items[cart_pk].pk: amount
                for cart_pk, amount in line_discounts.items()
            },
        )
        if loyalty_discount.amount > 0:
            add_line_discounts(
                lines,
                spread_by_remaining_value(lines, loyalty_discount.amount),
            )

    @staticmethod
    def _assign_shipping_provider(
        order_data: dict[str, Any], quote: CheckoutQuote
    ) -> None:
        """Give the order the delivery its quote priced.

        Sets ``shipping_kind`` and the ``shipping_provider`` row of the
        carrier the quote resolved (``CheckoutQuote.shipping_choice``):
        the one it charged for, a home delivery that named none included,
        so the price and the carrier always agree.
        """

        choice = quote.shipping_choice
        if choice is None:
            raise ValueError("a quote without a delivery has no carrier")
        code = choice.provider_code
        kind = choice.kind

        if code:
            provider = ShippingProvider.objects.filter(code=code).first()
            if provider is None:
                logger.warning(
                    "Unknown shipping_provider_code=%r — leaving Order "
                    "unlinked.",
                    code,
                )
            else:
                order_data["shipping_provider"] = provider

        order_data["shipping_kind"] = kind

    @staticmethod
    def _seed_estimated_delivery(order_data: dict[str, Any]) -> None:
        """Fix ``Order.estimated_delivery`` from the chosen rate at create.

        Runs after :meth:`_assign_shipping_provider`. Left unset when no
        provider resolved, the rate advertises no estimate, or the
        stored ``DISPATCH_CUTOFF`` is unreadable.
        """

        provider = order_data.get("shipping_provider")
        country_id = order_data.get("country_id")
        if provider is None or not country_id:
            return
        # The rate of the zone the order's destination resolves to: the
        # islands' own delivery days, where they have their own rate.
        rate = (
            destination_rates(country_id, order_data.get("region_id"))
            .filter(
                provider=provider,
                kind=order_data["shipping_kind"],
                is_active=True,
            )
            .first()
        )
        try:
            cutoff = configured_cutoff()
        except ValueError:
            # Advisory estimate inside the create-order transaction: a
            # bad stored setting must not lose the order. No date is
            # better than one computed from an invented cutoff.
            logger.exception("Estimated delivery skipped")
            return
        order_data["estimated_delivery"] = estimated_delivery(
            rate, timezone.now(), cutoff
        )

    @staticmethod
    def _seed_language_code(order_data: dict[str, Any]) -> None:
        """Capture the active locale into ``Order.language_code`` at create.

        ``Order.language_code`` exists for the email tasks
        (``send_order_confirmation_email``, ``send_order_status_update_
        email``, etc.) — they activate ``translation.override(get_order_
        language(order))`` before rendering. Without seeding here the
        column defaults to ``settings.LANGUAGE_CODE`` ("el") regardless
        of what locale the request was in, so a German shopper would
        get Greek emails for the rest of their order's lifecycle.

        Pulled from the request language
        ``core.middleware.locale.RequestLanguageMiddleware`` activates
        from the storefront's ``X-Language`` (``active_language_code``),
        so views don't need to thread a ``request`` argument through. A
        stray unknown code never lands in the DB.
        """
        if order_data.get("language_code"):
            return
        order_data["language_code"] = active_language_code()

    # Allow-list for keys we accept on ``order.metadata['meta']``. The
    # storefront proxy can only forward what's here; everything else
    # is dropped silently. Keeps the column from drifting into a free-
    # for-all and protects against a malicious client trying to stuff
    # PII into Meta event logs.
    _META_CONTEXT_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "fbp",
            "fbc",
            "client_user_agent",
            "client_ip_address",
            "event_ids",
            "consent",
        }
    )

    _META_EVENT_ID_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"purchase", "initiate_checkout", "add_payment_info"}
    )

    @classmethod
    def _sanitise_meta_context(
        cls, raw: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Filter the storefront-supplied meta dict down to known keys.

        Returns an empty dict when input is missing or malformed. The
        empty result is special-cased upstream to skip the ``meta``
        field on ``order.metadata`` entirely so it doesn't show up in
        admin as a phantom empty bag.
        """
        if not raw or not isinstance(raw, dict):
            return {}
        out: dict[str, Any] = {}
        for key in cls._META_CONTEXT_KEYS:
            if key not in raw:
                continue
            value = raw[key]
            if key == "event_ids" and isinstance(value, dict):
                event_ids = {
                    sub_key: str(sub_val)
                    for sub_key, sub_val in value.items()
                    if sub_key in cls._META_EVENT_ID_KEYS
                    and isinstance(sub_val, (str, int))
                    and str(sub_val)
                }
                if event_ids:
                    out["event_ids"] = event_ids
                continue
            if key == "consent" and isinstance(value, dict):
                # Only keep boolean fields we understand. ``ads`` is
                # the master gate — without it set to True the CAPI
                # dispatcher refuses to send.
                consent = {"ads": bool(value.get("ads"))}
                out["consent"] = consent
                continue
            if isinstance(value, str) and value.strip():
                # Cap raw strings at a sane length so a malicious
                # client can't bloat order rows.
                out[key] = value.strip()[:512]
        return out
