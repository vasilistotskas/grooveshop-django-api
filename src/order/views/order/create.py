from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import (
    PermissionDenied,
    ValidationError,
)
from rest_framework.request import Request
from rest_framework.response import Response

from cart.services import CartService
from core.cache_backend import REDIS_UNAVAILABLE
from core.client_ip import edge_client_ip
from order.checkout.attribution_service import OrderAttributionService
from order.checkout.legal_acceptance import (
    LEGAL_DOCUMENT_UNAVAILABLE_DETAIL,
    OrderLegalAcceptanceService,
)
from order.checkout.quote import (
    ExpectedTotal,
    OrderQuoteService,
    ShippingChoice,
)
from order.checkout.service import CheckoutService
from order.enum.create_error import (
    CART_CHANGED_CODE,
    TOTAL_CHANGED_CODE,
    OrderCreateErrorType,
)
from order.exceptions import (
    CartHasUnpaidOrderError,
    CartNotReadyError,
    InsufficientStockError,
    InvalidCouponError,
    InvalidGiftCardError,
    InvalidOrderDataError,
    OrderCartChangedError,
    OrderTotalChangedError,
    PayWayNotFoundError,
    PayWayUnavailableError,
    PickupPointUnfitError,
    ProductNotFoundError,
    ShippingAddressRefusedError,
    StockReservationError,
    UnpaidOrderLimitError,
)
from order.models.order import Order
from order.serializers.quote import CheckoutQuoteSerializer
from page_config.models import LegalDocumentUnavailableError
from pay_way.models import PayWay
from shipping.api_errors import PickupPointCheckUnavailable
from shipping.exceptions import (
    PickupPointCheckUnavailableError,
)
from shipping.interfaces import registered_providers
from tenant.internal import is_internal_caller

logger = logging.getLogger(__name__)


def meta_context_from(
    request: Request, raw: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The storefront's Meta context with the visitor's address set here.

    ``client_ip_address`` in the body is the caller's choice, so it is
    dropped. The address Meta receives is ``edge_client_ip(request)``, the
    visitor our Cloudflare edge vouched for, or none (``docs/client-ip.md``).
    A checkout that sent no other context (the shopper declined marketing
    cookies) stays without one.
    """
    context = {
        key: value
        for key, value in (raw or {}).items()
        if key != "client_ip_address"
    }
    if context and (ip := edge_client_ip(request)) is not None:
        context["client_ip_address"] = ip
    return context


# Not a docstring: drf-spectacular describes an operation with the first
# docstring in the view's MRO, so a docstring here would become the
# public description of every order operation that has none of its own.
class OrderCreateMixin:
    def create(self, request, *args, **kwargs):
        """
        Create an order from the cart, before any payment.

        Deliberately NOT wrapped in ``transaction.atomic``: the service
        owns the one transaction that creates the order, and asks the
        carrier for a live shipping price before it opens. A view-level
        block would put that HTTP call inside a transaction again, idle
        on a pooled connection that ``idle_in_transaction_session_timeout``
        kills.

        Every pay way creates the order first, under the locked quote
        that runs every refusal, so no money moves for an order that is
        refused. An offline pay way (cash on delivery, bank transfer) is
        collected later; an online one (Viva Wallet, Stripe) is paid
        afterwards on the provider's hosted page
        (``create_checkout_session``). Deductions covering the full total
        settle the order at once.

        **An agent checkout** (``agentCheckout``, from the agent gateway
        alone) places one order: a repeat answers 201 with the order it
        placed, before anything else is judged.

        Required request data:
        - pay_way_id: Payment method ID
        - Shipping address fields (first_name, last_name, email, street, etc.)
        The cart comes from the ``X-Cart-Id`` header.

        Returns:
            Response: Order details with 201 status on success

        Raises:
            ValidationError: If validation fails or required fields missing
        """

        try:
            # A repeat of an agent checkout is answered with its order
            # before anything is judged, the body's validation included:
            # that order took the stock and kept, emptied or deleted the
            # cart, and validation reads rows that can change after it
            # (an active carrier, a country, a region), so any check could
            # refuse the repeat of an order that exists.
            from_gateway = is_internal_caller(
                request.headers.get("X-Internal-Gateway", "")
            )
            if not from_gateway:
                self._refuse_agent_checkout(request)
            agent_checkout = (
                self._named_agent_checkout(request) if from_gateway else None
            )
            placed = self._order_placed_by(agent_checkout)
            if placed is not None:
                return self._order_response(request, placed)

            try:
                return self._validate_and_create(
                    request,
                    agent_checkout=agent_checkout,
                )
            except Exception:
                # Another call of this checkout committed its order after
                # the lookup above. Whatever this call was refused for
                # (the body's validation or the pay way, which read rows
                # that changed meanwhile, the cart that order emptied or
                # deleted, the stock it took, the unique index), its
                # answer is that order.
                placed = self._order_placed_by(agent_checkout)
                if placed is None:
                    raise
                return self._order_response(request, placed)

        except InsufficientStockError as e:
            logger.warning(
                "Insufficient stock for order creation: product_id=%s, available=%s, requested=%s",
                e.product_id,
                e.available,
                e.requested,
            )
            return Response(
                {
                    "detail": _("Insufficient stock for product"),
                    "error": {
                        "type": OrderCreateErrorType.INSUFFICIENT_STOCK,
                        "product_id": e.product_id,
                        "available": e.available,
                        "requested": e.requested,
                    },
                    "code": OrderCreateErrorType.INSUFFICIENT_STOCK,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except CartNotReadyError as e:
            # Before InvalidOrderDataError, which it subclasses. The
            # messages go out under ``cart`` for display; the client
            # branches on ``error.type``, never on their (translated) text.
            logger.warning("Cart not ready for checkout: %s", e)
            return Response(
                {
                    "detail": _("The cart cannot be checked out."),
                    "cart": e.errors,
                    "error": {
                        "type": (
                            OrderCreateErrorType.INSUFFICIENT_STOCK
                            if e.insufficient_stock
                            else OrderCreateErrorType.CART_INVALID
                        ),
                    },
                    "code": OrderCreateErrorType.INSUFFICIENT_STOCK
                    if e.insufficient_stock
                    else OrderCreateErrorType.CART_INVALID,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except StockReservationError as e:
            # A hold lapsed or was consumed between the cart check and its
            # conversion to a sale — the checkout can simply be retried.
            logger.warning("Stock reservation unavailable: %s", e)
            return Response(
                {
                    "detail": _(
                        "Your stock reservation is no longer valid. "
                        "Please try again."
                    ),
                    "error": {
                        "type": OrderCreateErrorType.RESERVATION_UNAVAILABLE,
                    },
                    "code": OrderCreateErrorType.RESERVATION_UNAVAILABLE,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except ProductNotFoundError as e:
            # A product of the cart was deleted while its stock was being
            # taken: the cart is no longer one that can be checked out.
            logger.warning("Product vanished during checkout: %s", e)
            return Response(
                {
                    "detail": _("The cart cannot be checked out."),
                    "error": {"type": OrderCreateErrorType.CART_INVALID},
                    "code": OrderCreateErrorType.CART_INVALID,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except PickupPointUnfitError as e:
            # Before InvalidOrderDataError, which it subclasses: the
            # locker is the shopper's choice to change, on its own field.
            raise ValidationError({e.field: [e.message]}, code=e.code) from e

        except CartHasUnpaidOrderError as e:
            # Before InvalidOrderDataError, which it subclasses. Answered
            # like the cart refusals of ``_get_cart_and_user``: the API
            # handler adds ``code`` and ``fields``. The sentence is
            # written here and names no order.
            raise ValidationError(
                {
                    "cart": [
                        _(
                            "An order placed from this cart is already "
                            "waiting for its payment. Pay for it or "
                            "cancel it before placing another."
                        )
                    ]
                },
                code="cart_has_unpaid_order",
            ) from e

        except UnpaidOrderLimitError as e:
            # Before InvalidOrderDataError, which it subclasses. On the
            # payment method: the customer pays for or cancels one of the
            # waiting orders, or chooses an offline method.
            raise ValidationError(
                {
                    "pay_way_id": [
                        _(
                            "You already have {count} orders waiting for "
                            "their payment. Pay for or cancel one before "
                            "placing another."
                        ).format(count=e.limit)
                    ]
                },
                code="unpaid_order_limit",
            ) from e

        except ShippingAddressRefusedError as e:
            # Before InvalidOrderDataError, which it subclasses: both the
            # view's pre-check and the locked re-check in
            # ``create_order_from_cart`` raise this error so they share one
            # response mapping.
            logger.warning(
                "Shipping address refused at order creation: fields=%s",
                sorted(e.field_errors),
            )
            raise ValidationError(e.field_errors, code=e.code) from e

        except InvalidOrderDataError as e:
            logger.warning("Invalid order data: %s", e)
            error_response = {
                "detail": _("Invalid order data"),
                "error": {
                    "type": OrderCreateErrorType.INVALID_ORDER_DATA,
                },
                "code": OrderCreateErrorType.INVALID_ORDER_DATA,
            }
            if e.field_errors:
                error_response["field_errors"] = e.field_errors
            return Response(
                error_response,
                status=status.HTTP_400_BAD_REQUEST,
            )

        except InvalidCouponError as e:
            logger.warning(
                "Coupon refused at order creation: code=%s reason=%s",
                e.code,
                e.reason,
            )
            return Response(
                {
                    "detail": _("The coupon code can no longer be used."),
                    "error": {
                        "type": OrderCreateErrorType.INVALID_COUPON,
                        "code": e.code,
                        "reason": e.reason,
                    },
                    "code": OrderCreateErrorType.INVALID_COUPON,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OrderTotalChangedError as e:
            # Nothing was created. The quote is what the order would
            # have been created at: the client shows it and asks again.
            # ``error.type`` is not ``total_changed`` yet, see
            # ``TOTAL_CHANGED_CODE``.
            return Response(
                {
                    "detail": _(
                        "The order total has changed. Review the new "
                        "total and place the order again."
                    ),
                    "error": {
                        "type": OrderCreateErrorType.INVALID_ORDER_DATA,
                        "quote": CheckoutQuoteSerializer(e.quote).data,
                    },
                    "code": TOTAL_CHANGED_CODE,
                },
                status=status.HTTP_409_CONFLICT,
            )

        except OrderCartChangedError as e:
            # Nothing was created: the order would have been made of
            # something else than what the buyer was shown. As for
            # ``total_changed``, the quote is the cart now and
            # ``error.type`` stays ``invalid_order_data``
            # (``CART_CHANGED_CODE``).
            return Response(
                {
                    "detail": _(
                        "Your cart has changed since its total was shown. "
                        "Review your order and place it again."
                    ),
                    "error": {
                        "type": OrderCreateErrorType.INVALID_ORDER_DATA,
                        "quote": CheckoutQuoteSerializer(e.quote).data,
                    },
                    "code": CART_CHANGED_CODE,
                },
                status=status.HTTP_409_CONFLICT,
            )

        except LegalDocumentUnavailableError as e:
            # A store fault, not the buyer's: the checkout linked a page
            # with no published text in this language, so nothing could
            # be accepted. Logged as an error so the store gets fixed.
            logger.error(
                "Order refused: legal page %r has no published text in %r",
                e.slug,
                e.language_code,
            )
            return Response(
                {
                    "detail": LEGAL_DOCUMENT_UNAVAILABLE_DETAIL,
                    "error": {
                        "type": OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE,
                        "document": e.slug,
                    },
                    "code": OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE,
                },
                status=status.HTTP_409_CONFLICT,
            )

        except InvalidGiftCardError as e:
            logger.warning(
                "Gift card refused at order creation: reason=%s", e.reason
            )
            return Response(
                {
                    "detail": _("The gift card cannot be used."),
                    "error": {
                        "type": OrderCreateErrorType.INVALID_GIFT_CARD,
                        "reason": e.reason,
                    },
                    "code": OrderCreateErrorType.INVALID_GIFT_CARD,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        except ValidationError as e:
            logger.warning("Validation error: %s", e)
            # Re-raised so the API handler adds code and fields.
            raise

        except PickupPointCheckUnavailableError as e:
            # Our cache is down, not the shopper's point wrong: a 503 with
            # Retry-After and no field (logged by ``pickup_point_address``).
            raise PickupPointCheckUnavailable() from e

        except REDIS_UNAVAILABLE:
            # Any other cache-held bound that fails closed: the strict-cache
            # middleware answers it with its coded 503, never a 500.
            raise

        except PermissionDenied:
            return Response(
                {
                    "detail": _(
                        "You do not have permission to perform this action."
                    ),
                    "code": "permission_denied",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

    def _validate_and_create(
        self,
        request,
        *,
        agent_checkout: UUID | None,
    ) -> Response:
        """Validate the body, pick the pay way's flow and create the order.

        Every refusal propagates to ``create``, which answers it, or with
        the order of an agent checkout that a racing call committed.
        """
        # Step 0: Validate the full request body through
        # OrderCreateFromCartSerializer so every field is type-checked,
        # cross-field rules (B2B, BoxNow) are applied, and the runtime
        # shape matches what the OpenAPI schema advertises.  All
        # subsequent helpers receive ``validated_data`` from this
        # serializer so they no longer touch ``request.data`` directly.
        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        validated_data = request_serializer.validated_data

        # Step 1: Get payment method to determine flow
        pay_way_id = validated_data["pay_way_id"]

        try:
            pay_way = OrderQuoteService.offered_pay_way(
                pay_way_id, ShippingChoice.of(validated_data)
            )
        except PayWayNotFoundError as e:
            raise ValidationError(
                {
                    "pay_way_id": [
                        _(
                            "Payment method with ID {pay_way_id} not found"
                        ).format(pay_way_id=pay_way_id)
                    ]
                },
                code="pay_way_not_found",
            ) from e
        except PayWayUnavailableError as e:
            raise ValidationError(
                {
                    "pay_way_id": [
                        _(
                            "The selected payment method is not available "
                            "for this order."
                        )
                    ]
                },
                code="pay_way_unavailable",
            ) from e

        return self._create_order(
            request,
            pay_way,
            validated_data,
            agent_checkout=agent_checkout,
        )

    def _create_order(
        self,
        request,
        pay_way: PayWay,
        validated_data: dict,
        *,
        agent_checkout: UUID | None,
    ) -> Response:
        """
        Create the order, PENDING, for every pay way.

        Deductions covering the FULL total (gift cards, a 100% promotion,
        a full loyalty redemption) settle it at once with no provider
        involved; otherwise an online order waits for the payment opened
        afterwards and an offline one for the courier or the transfer.
        ``validated_data`` comes from ``OrderCreateFromCartSerializer``
        and is already type-checked and cross-validated.
        """

        # Step 1: Get cart from request
        cart, user = self._get_cart_and_user(request)

        # The cart is validated by the service, under its row lock, and
        # after a repeat of the same checkout resumed the cart's unpaid
        # order (#694): that order holds the cart's stock, the last units
        # included, so a check here would refuse the repeat it resumes.

        # Step 3: Build and validate shipping address from validated data
        shipping_address = self._build_shipping_address_from_validated(
            validated_data
        )
        try:
            CheckoutService.validate_shipping_address(
                shipping_address, pay_way=pay_way
            )
        except DjangoValidationError as e:
            raise ShippingAddressRefusedError.from_validation_error(e) from e

        # Step 4: Get loyalty points to redeem (if any)
        loyalty_points_to_redeem = validated_data.get(
            "loyalty_points_to_redeem"
        )

        # Step 4.5: Pull Meta Pixel context for the offline path too —
        # COD orders trigger the canonical Purchase event from
        # ``order_paid`` so the dispatcher needs the same fbp/fbc.
        meta_context = meta_context_from(request, validated_data.get("meta"))

        # The legal texts the buyer accepts, resolved before anything is
        # created: a text the store cannot show
        # refuses the checkout here (``LegalDocumentUnavailableError``).
        legal_acceptance = OrderLegalAcceptanceService.accept(request)

        # Step 5: Create order from cart
        order = CheckoutService.create_order_from_cart(
            cart=cart,
            shipping_address=shipping_address,
            pay_way=pay_way,
            user=user,
            loyalty_points_to_redeem=loyalty_points_to_redeem,
            gift_card_codes=validated_data.get("gift_card_codes"),
            meta_context=meta_context,
            attribution=OrderAttributionService.input_from_request(
                request, validated_data.get("attribution")
            ),
            legal_acceptance=legal_acceptance,
            expected_total=self._expected_total(validated_data),
            expected_cart_digest=validated_data["expected_cart_digest"],
            agent_checkout=agent_checkout,
        )

        logger.info(
            "Order %s answers the checkout (order-first, %s) for user %s",
            order.id,
            pay_way.provider_code or "offline",
            user.id if user else "guest",
        )

        return self._order_response(request, order)

    def _order_response(self, request, order: Order) -> Response:
        """The answer to an order creation: the order, ``201``. A repeat
        of an agent checkout gets the same answer the call that created
        the order got."""
        response_serializer = self.get_response_serializer()(
            order, context={"request": request}
        )
        return Response(
            response_serializer.data, status=status.HTTP_201_CREATED
        )

    @staticmethod
    def _refuse_agent_checkout(request) -> None:
        """Refuse ``agentCheckout`` from a caller without the gateway's
        secret.

        Only the agent gateway names a checkout, so no one else can tie
        an order to one, or be answered an order by naming one. The field
        is refused, not dropped: a gateway whose secret Django does not
        hold would otherwise have its checkout ignored, and each repeat
        of an order whose answer it lost would place another.
        """
        data = request.data
        if isinstance(data, Mapping) and "agent_checkout" in data:
            raise ValidationError(
                {
                    "agent_checkout": [
                        _("Only the agent gateway can name an agent checkout.")
                    ]
                },
                code="agent_checkout_not_allowed",
            )

    def _named_agent_checkout(self, request) -> UUID | None:
        """The agent checkout the order is placed for, when the agent
        gateway names one.

        Asked only beside the gateway's shared secret
        (``X-Internal-Gateway``), as ``attribution.agentProtocol`` is
        believed: ``create`` checks it, and refuses the field from any
        other caller (``_refuse_agent_checkout``).

        Read from the raw body, through the request serializer's own
        ``agent_checkout`` field, before the body is validated: the
        lookup needs nothing else, and a repeat must not depend on the
        rest of the body still validating. A malformed value names no
        checkout here, and the body's validation refuses it.
        """
        data = request.data
        value = (
            data.get("agent_checkout") if isinstance(data, Mapping) else None
        )
        if value is None:
            return None
        field = self.get_request_serializer()().fields["agent_checkout"]
        try:
            return field.run_validation(value)
        except ValidationError:
            return None

    @staticmethod
    def _order_placed_by(agent_checkout: UUID | None) -> Order | None:
        if agent_checkout is None:
            return None
        placed = CheckoutService.order_for_agent_checkout(agent_checkout)
        if placed is not None:
            logger.info(
                "Agent checkout %s already placed order %s; answering it",
                agent_checkout,
                placed.id,
            )
        return placed

    @staticmethod
    def _expected_total(validated_data: dict) -> ExpectedTotal:
        """The total the client says it showed the buyer."""
        return ExpectedTotal(**validated_data["expected_total"])

    def _get_cart_and_user(self, request):
        """
        Helper method to get cart and user from request using CartService.

        Cart is identified via X-Cart-Id header (standard approach).
        Uses CartService pattern consistent with cart views.

        Note: For order creation, we need an existing cart with items.
        We use get_existing_cart() instead of get_or_create_cart() to ensure
        the cart already exists and is not created on-the-fly.
        """

        # Use CartService to get cart from X-Cart-Id header
        cart_service = CartService(request)
        cart = cart_service.get_existing_cart()

        if not cart:
            raise ValidationError(
                {
                    "cart": [
                        _(
                            "Cart not found. Please add items to cart before checkout."
                        )
                    ]
                },
                code="cart_not_found",
            )

        # Verify cart has items
        if not cart.items.exists():
            raise ValidationError(
                {
                    "cart": [
                        _("Cart is empty. Please add items before checkout.")
                    ]
                },
                code="cart_empty",
            )

        # Get user (None for guest orders)
        user = request.user if request.user.is_authenticated else None

        # Verify cart ownership for authenticated users
        if user and cart.user and cart.user.id != user.id:
            raise PermissionDenied(
                _("You do not have permission to access this cart."),
                code="cart_access_denied",
            )

        return cart, user

    def _build_shipping_address_from_validated(
        self, validated_data: dict
    ) -> dict:
        """Build the shipping-address dict from serializer-validated data.

        Uses ``validated_data`` (output of ``OrderCreateFromCartSerializer``)
        instead of ``request.data`` so callers always receive type-safe,
        cross-validated values that match the published OpenAPI schema.

        IMPORTANT: this dict is the only path by which the request body
        reaches ``CheckoutService.create_order_from_cart``. Every field the
        service reads must be forwarded here — silently dropping a key
        means the field is lost on the order without any error to the
        caller.
        """
        return {
            # Customer + address (always present)
            "first_name": validated_data.get("first_name"),
            "last_name": validated_data.get("last_name"),
            "email": validated_data.get("email"),
            "phone": validated_data.get("phone"),
            "street": validated_data.get("street"),
            "street_number": validated_data.get("street_number"),
            "address_line_2": validated_data.get("address_line_2", ""),
            "city": validated_data.get("city"),
            "zipcode": validated_data.get("zipcode"),
            "floor": validated_data.get("floor", ""),
            "location_type": validated_data.get("location_type", ""),
            "country_id": validated_data.get("country_id"),
            "region_id": validated_data.get("region_id"),
            "customer_notes": validated_data.get("customer_notes", ""),
            # B2B billing identity (Tier B — Τιμολόγιο Πώλησης). Empty for retail.
            "document_type": validated_data.get("document_type"),
            "billing_vat_id": validated_data.get("billing_vat_id", ""),
            "billing_country": validated_data.get("billing_country", ""),
            "billing_company_name": validated_data.get(
                "billing_company_name", ""
            ),
            "billing_tax_office": validated_data.get("billing_tax_office", ""),
            "billing_activity": validated_data.get("billing_activity", ""),
            "billing_street": validated_data.get("billing_street", ""),
            "billing_street_number": validated_data.get(
                "billing_street_number", ""
            ),
            "billing_city": validated_data.get("billing_city", ""),
            "billing_zipcode": validated_data.get("billing_zipcode", ""),
            # Registry-driven shipping dispatch: the quote prices this
            # ``(shipping_provider_code, shipping_kind)`` pair, and
            # ``_assign_shipping_provider`` gives the order its carrier.
            "shipping_provider_code": validated_data.get(
                "shipping_provider_code"
            ),
            "shipping_kind": validated_data.get("shipping_kind"),
            # What the body sent of each carrier's own fields
            # (``checkout_fields``): its pickup point and options, which
            # the carrier reads back from the payload.
            **{
                name: validated_data[name]
                for carrier in registered_providers()
                for name in carrier.checkout_fields()
                if name in validated_data
            },
        }
