import logging
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money

from b2b.services import B2BPricingService
from cart.checkout_reminder import end_reminders
from cart.models import Cart
from emails.models import EmailOptOut
from giftcard.services import GiftCardService
from loyalty.services import LoyaltyService
from order.checkout import supersede
from order.checkout.agent_checkout import AgentCheckout
from order.checkout.attribution import (
    AttributionInput,
)
from order.checkout.attribution_service import OrderAttributionService
from order.checkout.ga4_context import Ga4Context
from order.checkout.google_ads_context import (
    GoogleAdsContext,
    stored_context,
)
from order.checkout.legal_acceptance import (
    LegalAcceptance,
    OrderLegalAcceptanceService,
)
from order.checkout.order_fields import (
    CheckoutOrderFields,
    log_price_drift_if_needed,
)
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import CheckoutQuote, ExpectedTotal
from order.checkout.resume import (
    address_fingerprint,
    cart_lines,
    checkout_fingerprint,
    quantities_of,
)
from order.checkout.same_checkout import SameCheckout
from order.checkout.stock_consumption import CheckoutStockConsumption
from order.checkout.validation import CheckoutValidation
from order.enum.document_type import OrderDocumentTypeEnum
from order.enum.status import (
    OrderStatus,
    PaymentStatus,
)
from order.exceptions import (
    AgentCheckoutOrderedError,
    CartNotReadyError,
    InsufficientStockError,
    InvalidCouponError,
    InvalidGiftCardError,
    InvalidOrderDataError,
    OrderCartChangedError,
    OrderTotalChangedError,
    PaymentInProgressError,
    ProductNotFoundError,
    ShippingAddressRefusedError,
    ShippingPriceUnresolvedError,
    StockReservationError,
)
from order.models.item import OrderItem
from order.models.order import (
    AGENT_CHECKOUT_UNIQUE_CONSTRAINT,
    Order,
)
from order.models.stock_reservation import StockReservation
from order.payments.call_budget import CallBudget
from order.payments.cart_clear import clear_locked_cart_for_order
from order.payments.provider import OpenPayment
from order.payments.unpaid_orders import FINGERPRINT_KEY
from order.vat_snapshot import write_vat_lines
from pay_way.enum.settlement import PaySettlement
from promotion.engine.redemptions import record_redemptions
from shipping.services import ShippingService
from user.models.account import UserAccount
from user.services.subscription import (
    lock_account,
    refuse_marketing_without_consent,
)

logger = logging.getLogger(__name__)


def _violated_constraint(error: IntegrityError) -> str | None:
    """The constraint a database integrity error names, when the driver
    says (psycopg reports it as ``diag.constraint_name``, which for a
    unique index is the index name)."""
    diagnostics = getattr(error.__cause__, "diag", None)
    return getattr(diagnostics, "constraint_name", None)


class CheckoutService:
    @classmethod
    def _resolve_live_shipping(
        cls, cart, *, user, shipping_address: dict[str, Any]
    ) -> None:
        """Have the carrier's live price resolved BEFORE any row is locked.

        Both creation paths call it ahead of their transaction. A carrier
        call can take seconds, and inside the transaction it would hold
        the cart row and whatever the quote locks (promotions, the
        customer, gift cards) for that long, which every checkout sharing
        one of them waits behind. The locked quote then reads the answer
        from the carrier adapter's cache and never calls out
        (``OrderQuoteService.resolve_live_shipping``).

        The cart's wholesale prices are bound first, as the locked half
        binds them, so both weigh the same parcel.
        """

        B2BPricingService.bind_cart(cart, user)
        OrderQuoteService.resolve_live_shipping(
            cart,
            user=user,
            email=shipping_address.get("email") or "",
            shipping=CheckoutOrderFields._shipping_choice(shipping_address),
        )

    @classmethod
    def _quote_under_lock(
        cls,
        cart,
        *,
        user,
        pay_way,
        shipping_address: dict[str, Any],
        loyalty_points_to_redeem: int | None,
        gift_card_codes: list[str] | None,
        expected_total: ExpectedTotal,
        expected_cart_digest: str,
    ) -> CheckoutQuote:
        """The total an order is created at, computed once.

        Runs inside the caller's order-create transaction, after the
        cart row is locked and its wholesale prices are bound.
        ``OrderQuoteService.quote(lock=True)`` locks the candidate
        Promotion rows, the customer's row (loyalty) and the gift cards
        until commit, so the usage limits it enforced, the points it
        priced and the card balances it planned cannot be raced, and a
        refused attached coupon raises ``InvalidCouponError`` rather
        than silently charging the undiscounted total.

        ``expected_total`` is the total the client showed the buyer.
        When it is not the amount due computed here, nothing is created:
        ``OrderTotalChangedError`` carries the quote. Prices, VAT,
        promotions, rates and pay-way fees can all change between the
        last render and the order, and this is the one place a change
        is caught for a pay way with no provider amount to compare.

        ``expected_cart_digest`` is the quote's ``cart_digest`` the
        client showed. When it is not this quote's, the order would be
        made of something else than what the buyer saw (a line swapped
        at the same price, another pickup point), and
        ``OrderCartChangedError`` refuses it first, whatever the total.
        """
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
        if expected_cart_digest != quote.cart_digest:
            logger.info(
                "Order refused for cart %s: it changed since its quote",
                cart.uuid,
            )
            raise OrderCartChangedError(quote)
        if expected_total != quote.expected_total:
            logger.info(
                "Order refused for cart %s: the client expected %s, the "
                "total is %s",
                cart.uuid,
                expected_total,
                quote.expected_total,
            )
            raise OrderTotalChangedError(quote)
        return quote

    @staticmethod
    def _require_quoted_total(order: Order, quoted: Money) -> None:
        """Refuse an order whose rows do not add up to its quote.

        The quote is the total the buyer was shown and
        ``expected_total`` was compared with;
        ``Order.calculate_order_total_amount`` is what the order stores
        and is charged for. They are one figure because the order is
        built from the quote's rows. A charge added to one and not the
        other, or a cart line changed between the quote and the line
        lock, must fail here and roll the creation back, not surface as
        a payment that does not match its order.
        """
        if ExpectedTotal.of(order.amount_due) != ExpectedTotal.of(quoted):
            logger.error(
                "Order total %s is not its quote's %s; creation rolled back",
                order.amount_due,
                quoted,
            )
            raise InvalidOrderDataError(
                "the order's rows do not add up to the total it was quoted at"
            )

    @staticmethod
    def _refuse_marketing(order: Order, *, account: UserAccount | None) -> None:
        """The buyer refused, on this checkout, the marketing mail sent
        without consent: for the order's address and, signed in, for their
        *account*'s (None for a guest), which may be another. The caller's
        account, not the order's: a resumed order may have been placed as a
        guest. Recorded in the order's transaction, so an order that is
        refused or rolled back records nothing."""
        refuse_marketing_without_consent(
            *([] if account is None else [account]),
            order,
            source=EmailOptOut.Source.CHECKOUT,
        )

    @classmethod
    def create_order_from_cart(
        cls,
        *,
        cart,
        shipping_address: dict[str, Any],
        pay_way,
        user=None,
        loyalty_points_to_redeem: int | None = None,
        gift_card_codes: list[str] | None = None,
        meta_context: dict[str, Any] | None = None,
        ga4_context: Ga4Context | None = None,
        google_ads_context: GoogleAdsContext | None = None,
        attribution: AttributionInput | None = None,
        legal_acceptance: LegalAcceptance,
        marketing_opt_out: bool = False,
        expected_total: ExpectedTotal,
        expected_cart_digest: str,
        agent_checkout: UUID | None = None,
    ) -> Order:
        """
        Create an order from a cart: the one creation path.

        Every pay way creates the order first. An offline one (COD, bank
        transfer) is collected later; an online one (Viva Wallet,
        Stripe) is created PENDING with no payment, and the shopper pays
        it afterwards on the provider's hosted page. No money moves
        before the locked quote below has run every refusal. When the cart
        has an earlier unpaid order whose payment is still open, that
        payment is ended at its provider between two runs of the locked
        half (``order.checkout.supersede``), never inside one: call this
        outside any transaction. It performs
        the following steps:
        0. Locks the cart; returns the order this agent checkout already
           created, if any (idempotent)
        1. Validates cart items still exist and prices match
        2. Validates shipping address completeness
        3. Gets or creates stock reservations for cart session, and
           cancels the cart's earlier unpaid order, which this one replaces
        4. Creates Order with status=PENDING, payment_status=PENDING
        5. Creates OrderItems from CartItems
        6. Converts stock reservations to decrements via StockManager
        7. Sets payment_id for offline payments (skipped for online providers)
        8. Clears cart
        9. Returns order in PENDING status

        Args:
            cart: Cart object containing items to order
            shipping_address: Dictionary with shipping address fields
            pay_way: PayWay object for payment method
            user: Optional UserAccount (None for guest orders)
            marketing_opt_out: The buyer refuses the marketing email sent
                without consent; recorded for the order's email and, signed
                in, for the account's

        Returns:
            Order: Created order in PENDING status

        Raises:
            InvalidOrderDataError: If validation fails
            InsufficientStockError: If stock unavailable
            OrderTotalChangedError: If ``expected_total`` is not the
                amount due computed under lock
            OrderCartChangedError: If ``expected_cart_digest`` is not the
                cart digest computed under lock
            AgentCheckoutOrderedError: If another call of
                ``agent_checkout`` committed its order first
            PaymentInProgressError: If the cart's earlier unpaid order
                was paid, may still be, or could not be closed

        Example:
            >>> order = CheckoutService.create_order_from_cart(
            ...     cart=cart,
            ...     shipping_address={
            ...         'first_name': 'John',
            ...         'last_name': 'Doe',
            ...         'email': 'john@example.com',
            ...         'street': 'Main St',
            ...         'street_number': '123',
            ...         'city': 'Athens',
            ...         'zipcode': '12345',
            ...         'country_id': 'GR',
            ...         'phone': '+30123456789'
            ...     },
            ...     pay_way=pay_way,
            ...     user=user,
            ...     legal_acceptance=legal_acceptance,
            ...     expected_total=quote.expected_total,
            ...     expected_cart_digest=quote.cart_digest,
            ... )
        """
        cls._resolve_live_shipping(
            cart, user=user, shipping_address=shipping_address
        )
        ended: dict[int, OpenPayment] = {}
        budget: CallBudget | None = None
        rounds = 0
        while True:
            try:
                return cls._create_order_locked(
                    cart=cart,
                    shipping_address=shipping_address,
                    pay_way=pay_way,
                    user=user,
                    loyalty_points_to_redeem=loyalty_points_to_redeem,
                    gift_card_codes=gift_card_codes,
                    meta_context=meta_context,
                    ga4_context=ga4_context,
                    google_ads_context=google_ads_context,
                    attribution=attribution,
                    legal_acceptance=legal_acceptance,
                    marketing_opt_out=marketing_opt_out,
                    expected_total=expected_total,
                    expected_cart_digest=expected_cart_digest,
                    agent_checkout=agent_checkout,
                    ended=ended,
                )
            except supersede.AnotherRoundError as another:
                # Rolled back, so nothing is locked while a provider answers.
                rounds += 1
                if rounds > supersede.MAX_ROUNDS:
                    raise PaymentInProgressError(
                        f"cart {cart.uuid} keeps getting new payments"
                    ) from another
                if another.to_end:
                    budget = budget or CallBudget(supersede.PROVIDER_SECONDS)
                    ended |= supersede.end_payments(
                        another.to_end, budget=budget
                    )
            except ShippingPriceUnresolvedError:
                CheckoutValidation._refuse_unpriced(
                    cart,
                    user=user,
                    pay_way=pay_way,
                    shipping_address=shipping_address,
                    loyalty_points_to_redeem=loyalty_points_to_redeem,
                    gift_card_codes=gift_card_codes,
                )

    @classmethod
    @transaction.atomic
    def _create_order_locked(
        cls,
        *,
        cart,
        shipping_address: dict[str, Any],
        pay_way,
        user,
        loyalty_points_to_redeem: int | None,
        gift_card_codes: list[str] | None,
        meta_context: dict[str, Any] | None,
        ga4_context: Ga4Context | None,
        google_ads_context: GoogleAdsContext | None,
        attribution: AttributionInput | None,
        legal_acceptance: LegalAcceptance,
        marketing_opt_out: bool,
        expected_total: ExpectedTotal,
        expected_cart_digest: str,
        agent_checkout: UUID | None,
        ended: dict[int, OpenPayment],
    ) -> Order:
        """The locked half of ``create_order_from_cart``: one
        transaction, no carrier call (the live price was resolved before
        it opened; one the cache does not hold raises
        ``ShippingPriceUnresolvedError``) and no provider call (an earlier
        order whose payment is not in *ended* raises
        ``supersede.AnotherRoundError``)."""
        try:
            # Lock the Cart row immediately so concurrent checkouts on the
            # same cart are serialised.  Must happen before any reads so
            # validate_cart_for_checkout sees the locked snapshot.
            cart = Cart.objects.select_for_update().filter(pk=cart.pk).first()

            # A repeat of this agent checkout answers with its order,
            # before the refusals below: that order took the stock, and
            # the cart it kept or emptied would refuse the repeat.
            if agent_checkout is not None:
                existing_order = AgentCheckout.order_for_agent_checkout(
                    agent_checkout
                )
                if existing_order is not None:
                    return existing_order

            if cart is None:
                raise CartNotReadyError.from_validation(
                    {
                        "valid": False,
                        "errors": [_("Cart is empty")],
                        "warnings": [],
                        "insufficient_stock": False,
                    }
                )

            AgentCheckout._refuse_agent_order_on_unpaid_cart(cart, attribution)

            # Right after the cart and before any order: an address being
            # proven holds its account when it claims the guest orders, one
            # of which may be resumed below. Nothing for an account deleted
            # meanwhile.
            account = (
                lock_account(user.pk)
                if marketing_opt_out and user is not None
                else None
            )

            # The same checkout made again returns the cart's unpaid order
            # and its payment link (#694), before the cart is validated:
            # that order holds the cart's stock, the last units included.
            resumed = SameCheckout._resume_same_checkout(
                cart,
                user=user,
                pay_way=pay_way,
                shipping_address=shipping_address,
                loyalty_points_to_redeem=loyalty_points_to_redeem,
                gift_card_codes=gift_card_codes,
                meta_context=meta_context,
                ga4_context=ga4_context,
                google_ads_context=google_ads_context,
                legal_acceptance=legal_acceptance,
                expected_total=expected_total,
                expected_cart_digest=expected_cart_digest,
            )
            if resumed is not None:
                end_reminders(cart)
                if marketing_opt_out:
                    cls._refuse_marketing(resumed, account=account)
                return resumed

            # Step 1: Validate cart for checkout
            validation_result = CheckoutValidation.validate_cart_for_checkout(
                cart
            )
            if not validation_result.get("valid", False):
                raise CartNotReadyError.from_validation(validation_result)

            # Step 2: Validate shipping address
            try:
                CheckoutValidation.validate_shipping_address(
                    shipping_address, pay_way=pay_way
                )
            except ValidationError as e:
                raise ShippingAddressRefusedError.from_validation_error(
                    e
                ) from e

            # Step 2.3: An online order holds its stock until it is paid
            # or auto-canceled; bound how many one customer can hold.
            AgentCheckout._enforce_unpaid_order_limit(
                cart=cart,
                pay_way=pay_way,
                user=user,
                email=shipping_address.get("email") or "",
            )

            # Step 2.4: Re-bind wholesale pricing on the LOCKED cart —
            # the refetch above produced a fresh instance. Everything
            # below (promotion gating, totals, shipping threshold,
            # payment fee, item price snapshots) must see the same
            # prices the cart preview showed.

            B2BPricingService.bind_cart(cart, user)

            # Wholesale minimum-order-value gate (standard B2B term).
            # The order exists before any payment, so this refusal is
            # the only one needed.
            unmet_minimum = B2BPricingService.min_order_value_unmet(cart)
            if unmet_minimum is not None:
                raise InvalidOrderDataError(
                    str(
                        _(
                            "The order total is below this wholesale "
                            "tier's minimum of {minimum}."
                        ).format(minimum=unmet_minimum)
                    )
                )

            # Step 2.5: The total, once, under lock (promotions, the
            # customer's points, the gift cards): what the client's
            # expected total is compared with, and what the order below
            # is built from. The payment is opened for this order's own
            # amount afterwards, so no provider amount is compared here.
            quote = cls._quote_under_lock(
                cart,
                user=user,
                pay_way=pay_way,
                shipping_address=shipping_address,
                loyalty_points_to_redeem=loyalty_points_to_redeem,
                gift_card_codes=gift_card_codes,
                expected_total=expected_total,
                expected_cart_digest=expected_cart_digest,
            )
            charges = quote.charges()
            promo_result = quote.promotion

            # Step 2.6: The cart's earlier unpaid orders, which this one
            # replaces (#694), the very ones the quote was priced without.
            # After every refusal above, so no payment is ended for an
            # order that is not placed.
            earlier = supersede.orders_to_replace(
                cart, ended=ended, priced_without=quote.replaceable.ids
            )

            # Step 3: Get stock reservations for cart session
            # Reservations are identified by cart.uuid (session_id)
            reservations = list(
                StockReservation.objects.filter(
                    session_id=str(cart.uuid), consumed=False
                ).select_related("product")
            )

            # Lock the CartItem rows within the same transaction to
            # prevent concurrent mutations while we process them.
            # ``of=("self",)``: without it the join also locked every
            # product row, in this cart's line order, and two carts that
            # share products in different line orders deadlocked. The
            # products are locked next, in pk order.
            cart_items = list(
                cart.items.select_for_update(of=("self",)).select_related(
                    "product"
                )
            )
            CheckoutStockConsumption._lock_order_products(
                cart_items=cart_items,
                reservations=reservations,
                promo_result=promo_result,
                replaced=earlier.replaced,
            )
            supersede.replace(earlier.replaced)

            # Reservations (active, expired, or duplicated) are reconciled
            # against the cart in Step 6 via _consume_stock_for_order, which
            # releases every hold and decrements physical stock by the cart
            # quantity. Expired holds therefore need no special handling
            # here: a lapsed hold whose stock was taken by another session
            # simply fails the decrement and rolls the whole checkout back.

            # Step 4: Create Order with PENDING status
            # Determine target currency from shipping address or default
            target_currency = settings.DEFAULT_CURRENCY

            # Build order data
            order_data = {
                "user": user if user and user.is_authenticated else None,
                "pay_way": pay_way,
                "payment_id": None,  # Will be set after order creation
                "payment_status": PaymentStatus.PENDING,
                "status": OrderStatus.PENDING,
                "agent_checkout": agent_checkout,
                # Shipping address fields
                "first_name": shipping_address.get("first_name"),
                "last_name": shipping_address.get("last_name"),
                "email": shipping_address.get("email"),
                "street": shipping_address.get("street"),
                "street_number": shipping_address.get("street_number"),
                "address_line_2": shipping_address.get("address_line_2", ""),
                "city": shipping_address.get("city"),
                "zipcode": shipping_address.get("zipcode"),
                "country_id": shipping_address.get("country_id"),
                "region_id": shipping_address.get("region_id"),
                "phone": shipping_address.get("phone"),
                "customer_notes": shipping_address.get("customer_notes", ""),
                # B2B billing identity — empty for retail (Tier A),
                # populated for Τιμολόγιο Πώλησης (Tier B). The
                # serializer already normalised these (stripped
                # EL/GR prefix, uppercased country).
                "billing_vat_id": shipping_address.get("billing_vat_id", ""),
                "billing_country": shipping_address.get("billing_country", ""),
                "billing_company_name": shipping_address.get(
                    "billing_company_name", ""
                ),
                "billing_tax_office": shipping_address.get(
                    "billing_tax_office", ""
                ),
                "billing_activity": shipping_address.get(
                    "billing_activity", ""
                ),
                "billing_street": shipping_address.get("billing_street", ""),
                "billing_street_number": shipping_address.get(
                    "billing_street_number", ""
                ),
                "billing_city": shipping_address.get("billing_city", ""),
                "billing_zipcode": shipping_address.get("billing_zipcode", ""),
                "document_type": (
                    shipping_address.get("document_type")
                    or OrderDocumentTypeEnum.RECEIPT
                ),
            }

            # Shipping, its carrier and the pay-way fee are the quote's:
            # the parcel it weighed (gifts included) is the one the
            # shipment is created for.
            parcel_items = list(quote.parcel_items)
            order_data["shipping_price"] = charges.shipping.price
            order_data["payment_method_fee"] = charges.payment_fee.amount

            CheckoutOrderFields._assign_shipping_provider(order_data, quote)
            CheckoutOrderFields._seed_language_code(order_data)
            CheckoutOrderFields._seed_estimated_delivery(order_data)

            order = Order.objects.create(**order_data)
            OrderAttributionService.record(
                order, attribution or AttributionInput(), cart=cart
            )
            OrderLegalAcceptanceService.record(order, legal_acceptance)

            # Set payment_id for offline settlements only. Providers
            # that settle by hosted redirect get their payment_id from
            # the webhook once the shopper has actually paid.
            if PaySettlement(pay_way.settlement) != PaySettlement.ONLINE:
                order.payment_id = f"offline_{order.uuid}"
                order.save(update_fields=["payment_id"])

            # Provider-agnostic shipment row creation via the registry.

            ShippingService.create_shipment_row_for_order(
                order, payload=shipping_address, items=parcel_items
            )

            # Initialize metadata with cart snapshot
            order.metadata = {
                "cart_snapshot": {
                    "cart_id": cart.id,
                    "cart_uuid": str(cart.uuid),
                    "total_items": cart.total_items,
                    "total_price": str(cart.total_price.amount),
                    "currency": str(cart.total_price.currency),
                },
                # Derived, not hardcoded. The ``is_online_payment`` guard
                # further up governs only ``payment_id``; this dict was
                # assigned unconditionally, so every card order recorded
                # itself as offline — 78 of them in production, including
                # Viva charges carrying a real provider payment_id.
                # Nothing reads the key (myDATA's ``_pick_payment_type``
                # works off the invoice's payment_id and pay_way), so it
                # misled no logic — it misled whoever reads order
                # metadata to diagnose a payment.
                # The settlement itself, not a two-way summary of
                # it: "offline" could not tell cash to a courier
                # from a card at a locker terminal, which is the
                # distinction the whole shipping layer turns on.
                "payment_type": pay_way.settlement,
            }
            if PaySettlement(pay_way.settlement) == PaySettlement.ONLINE:
                # What a repeat of this checkout is recognised by
                # (``_resume_same_checkout``); an HMAC, and personal
                # (``Order.PERSONAL_METADATA``).
                order.metadata[FINGERPRINT_KEY] = {
                    "checkout": checkout_fingerprint(
                        quote,
                        pay_way=pay_way,
                        shipping_address=shipping_address,
                        loyalty_points=loyalty_points_to_redeem,
                        gift_card_codes=gift_card_codes,
                    ),
                    "address": address_fingerprint(order),
                    "lines": cart_lines(quantities_of(cart_items)),
                }
            # Wholesale audit: which group priced this order. The line
            # prices are already snapshotted on OrderItem rows — this
            # records WHY they differ from retail.
            b2b_context = getattr(cart, "_b2b_pricing", None)
            if b2b_context is not None:
                order.metadata["b2b_pricing"] = {
                    "group_id": b2b_context.group.pk,
                    "group_name": b2b_context.group.name,
                    "discount_percent": str(b2b_context.group.discount_percent),
                }
            sanitised_meta = CheckoutOrderFields._sanitise_meta_context(
                meta_context
            )
            if sanitised_meta:
                order.metadata["meta"] = sanitised_meta
            if ga4_context:
                order.metadata["ga4"] = dict(ga4_context)
            if google_ads_context:
                order.metadata["google_ads"] = stored_context(
                    google_ads_context
                )

            # Step 5: Create OrderItems from CartItems
            # Cart item pk -> the line written for it: the promotion
            # engine reports each promotion's money per cart item, and
            # the order lines snapshot it below.
            order_items: dict[int, OrderItem] = {}
            for cart_item in cart_items:
                product = cart_item.product
                quantity = cart_item.quantity

                # Validate product still exists and has stock
                if not product:
                    raise InvalidOrderDataError(
                        str(_("Product is required for order items"))
                    )

                if quantity <= 0:
                    raise InvalidOrderDataError(
                        str(
                            _(
                                "Invalid quantity {quantity} for product {product_id}"
                            ).format(
                                quantity=quantity,
                                product_id=product.id,
                            )
                        )
                    )

                # Get the line price — bound-aware: a wholesale cart's
                # items carry their group price — and convert currency
                # if needed
                product_price = cart_item.final_price
                if product_price.currency != target_currency:
                    item_price = Money(product_price.amount, target_currency)
                else:
                    item_price = product_price

                log_price_drift_if_needed(cart_item, item_price)

                # bulk_create cannot be used here: the post_save signal
                # on OrderItem (handle_order_item_post_save) writes an
                # OrderHistory audit note for each new item and is the
                # canonical creation hook. bulk_create skips all signals.
                # The loop is already inside @transaction.atomic so all
                # inserts land in one DB round-trip on commit.
                order_items[cart_item.pk] = OrderItem.objects.create(
                    order=order,
                    product=product,
                    quantity=quantity,
                    price=item_price,
                    # The rate the cart backed this price's VAT out of —
                    # frozen on the line so the invoice and myDATA split
                    # ``price`` at it, whatever the catalogue says later.
                    vat_rate=cart_item.vat_percent,
                    recommendation_impression_id=(
                        cart_item.recommendation_impression_id
                    ),
                )

            # Step 6: Reconcile reservations against the cart and decrement
            # physical stock exactly once per product (guards against
            # duplicate/missing/expired reservations double-decrementing,
            # over-selling, or skipping the decrement).
            reservation_ids = CheckoutStockConsumption._consume_stock_for_order(
                order=order,
                cart=cart,
                cart_items=cart_items,
                reservations=reservations,
            )

            # Store reservation IDs in order metadata
            order.metadata["stock_reservation_ids"] = reservation_ids

            # FREE_GIFT entitlements become zero-price lines (stock
            # decremented directly; an out-of-stock gift is skipped,
            # never a blocker).
            CheckoutOrderFields._inject_promotion_gifts(
                order, promo_result, target_currency
            )

            # Step 6.5: Apply loyalty points redemption if requested
            loyalty_discount = Money(0, target_currency)
            if quote.loyalty_points:
                try:
                    # Redeem points and get discount amount
                    discount_amount = LoyaltyService.redeem_points(
                        user=user,
                        points_amount=quote.loyalty_points,
                        currency=str(target_currency),
                        order=order,
                        # The cap the quote priced it under: the goods
                        # after promotions, never shipping or a fee.
                        max_discount=quote.free_threshold_value.amount,
                    )
                    loyalty_discount = Money(discount_amount, target_currency)

                    # Store loyalty redemption in order metadata
                    order.metadata["loyalty_redemption"] = {
                        "points_redeemed": quote.loyalty_points,
                        "discount_amount": str(discount_amount),
                        "currency": str(target_currency),
                    }

                    logger.info(
                        "Applied loyalty discount of %s %s (%s points) to order %s",
                        discount_amount,
                        target_currency,
                        quote.loyalty_points,
                        order.id,
                    )
                except ValidationError:
                    raise
                except Exception as e:
                    logger.exception(
                        "Failed to apply loyalty discount to order %s",
                        order.id,
                    )
                    # Fail loud. No provider amount guards order creation,
                    # so swallowing this charged the shopper the undiscounted
                    # total while the checkout sidebar had shown the
                    # discount and the points stayed unspent: a refused
                    # discount must never charge more than was shown.
                    # Raising rolls
                    # the whole creation back so the shopper retries and
                    # sees a price that matches what they are charged.
                    raise InvalidOrderDataError(
                        str(_("Loyalty redemption failed."))
                    ) from e

            # Step 6.6: Record promotion redemptions (rows + metadata)
            # for the evaluation done under lock at Step 2.5.
            order.discount_amount = record_redemptions(order, promo_result)
            order.loyalty_discount = loyalty_discount
            CheckoutOrderFields._snapshot_line_discounts(
                order_items, promo_result, loyalty_discount
            )

            # Step 6.7: Record the gift-card plan the quote locked. The
            # cards are payment, not discount: they settled what was
            # still due after the promotion and loyalty deductions.

            order.gift_card_amount = GiftCardService.record_plan(
                charges.gift_cards, order
            )

            # Persist the deductions so they survive on the order, then
            # let calculate_order_total_amount() be the single authority
            # on what the customer owes. Subtracting here and leaving
            # the order's own total undiscounted is what let every
            # charge site bill the full amount while the points were
            # burnt.
            order.amount_due = order.calculate_order_total_amount()
            cls._require_quoted_total(order, charges.amount_due)
            order.save(
                update_fields=[
                    "discount_amount",
                    "discount_amount_currency",
                    "loyalty_discount",
                    "loyalty_discount_currency",
                    "gift_card_amount",
                    "gift_card_amount_currency",
                    "amount_due",
                    "amount_due_currency",
                    "metadata",
                ]
            )

            # Items, discounts and charges are final: keep what the
            # receipt will bill, so every sales figure reads it
            # (order.vat_snapshot).
            write_vat_lines(order)

            # Step 6.8: Deductions covering the FULL total settle the
            # order right here — no provider ever gets involved (a
            # zero-amount PaymentIntent would be rejected anyway).
            # Gift cards are the usual cause; a 100% promotion or a
            # full loyalty redemption produces the same zero
            # remainder and settles identically. Anything LESS than
            # full coverage on an online pay way leaves the order
            # PENDING for the remainder: the payment is opened later
            # (``create_checkout_session``), for every provider alike.
            deductions_present = (
                order.gift_card_amount.amount > 0
                or order.discount_amount.amount > 0
                or order.loyalty_discount.amount > 0
            )
            fully_covered = deductions_present and order.amount_due.amount == 0
            if fully_covered:
                if order.gift_card_amount.amount > 0:
                    settle_id = f"GIFTCARD_{order.uuid}"
                    settle_method = "gift_card"
                else:
                    settle_id = f"DISCOUNT_{order.uuid}"
                    settle_method = "discount"
                order.mark_as_paid(
                    payment_id=settle_id,
                    payment_method=settle_method,
                )

            # The shopper did not leave the checkout: no reminder follows,
            # also on a cart kept until its online payment.
            end_reminders(cart)

            # Step 7: Clear cart
            # Keep the cart while the shopper still owes a hosted
            # payment — see Order.awaits_online_payment. It clears inside
            # the payment settlement transaction instead (#839).
            if order.awaits_online_payment and not fully_covered:
                logger.info(
                    "Kept cart %s — order %s awaits online payment",
                    cart.uuid,
                    order.id,
                )
            else:
                clear_locked_cart_for_order(order, cart)
                logger.info("Cleared cart %s after order creation", cart.uuid)

            # Step 8: Dispatch shipment creation for true offline payments
            # (COD, Bank Transfer) and fully-gift-card-settled orders.
            # An online pay way (Viva Wallet, Stripe) defers dispatch to
            # the payment webhook so the courier voucher only mints after
            # the shopper actually pays.
            if (
                PaySettlement(pay_way.settlement) != PaySettlement.ONLINE
                or fully_covered
            ):
                ShippingService.dispatch_create_shipment_task(order)

            supersede.note_earlier_orders(earlier, order)

            # Last: its unique index makes another order of the same address
            # wait, so nothing is locked after it.
            if marketing_opt_out:
                cls._refuse_marketing(order, account=account)

            # Step 9: Return order in PENDING status
            logger.info(
                "Order %s created successfully from cart %s (%s)",
                order.id,
                cart.uuid,
                pay_way.provider_code or "offline",
            )

            return order

        except (
            ProductNotFoundError,
            InsufficientStockError,
            StockReservationError,
            InvalidCouponError,
            InvalidGiftCardError,
            InvalidOrderDataError,
            OrderTotalChangedError,
            OrderCartChangedError,
            PaymentInProgressError,
            supersede.AnotherRoundError,
        ):
            raise
        except Exception as e:
            if (
                isinstance(e, IntegrityError)
                and agent_checkout is not None
                and _violated_constraint(e) == AGENT_CHECKOUT_UNIQUE_CONSTRAINT
            ):
                # Another call of this checkout, on another cart (one
                # cart's calls serialise on its lock), committed first.
                raise AgentCheckoutOrderedError(agent_checkout) from e
            logger.exception(
                "Unexpected error creating order from cart",
            )
            # Logged above, never quoted: *e* can be a database error, whose
            # text is not the shopper's to read.
            raise InvalidOrderDataError(
                str(_("The order could not be created."))
            ) from e
