from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from django.conf import settings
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
from core.client_ip import edge_client_ip
from order.checkout.agent_checkout import AgentCheckout
from order.checkout.attribution_service import OrderAttributionService
from order.checkout.legal_acceptance import (
    LegalAcceptance,
    OrderLegalAcceptanceService,
)
from order.checkout.pay_way_quote import PayWayQuote
from order.checkout.quote_types import ExpectedTotal, ShippingChoice
from order.checkout.service import CheckoutService
from order.checkout.validation import CheckoutValidation
from order.exceptions import (
    PayWayNotFoundError,
    PayWayUnavailableError,
    ShippingAddressRefusedError,
)
from order.models.order import Order
from order.serializers.shown_legal_documents import (
    ShownLegalDocumentsSerializer,
)
from order.views.order.create_errors import checkout_error_response
from pay_way.models import PayWay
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

        **The legal texts** come next (``_legal_acceptance``), before the
        body is validated and the cart is looked up, which both write: a
        request whose texts the store cannot show, or whose buyer was shown
        another version, is refused with nothing changed.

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
                request.headers.get("X-Internal-Gateway", ""),
                secret=settings.AGENT_GATEWAY_INTERNAL_SECRET,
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
                    legal_acceptance=self._legal_acceptance(request),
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

        except Exception as error:
            response = checkout_error_response(error)
            if response is None:
                raise
            return response

    @staticmethod
    def _legal_acceptance(request) -> LegalAcceptance:
        """The legal texts the buyer accepts, judged before anything else.

        Needs only the request's language and store, and ``legalDocuments``
        validated alone (``ShownLegalDocumentsSerializer``). It runs before
        the body's validation, which can resync a carrier's pickup-point
        catalogue, and before the cart is looked up, which merges a guest
        cart into a signed-in buyer's, moves stock holds and records the
        cart's activity. So a text the store cannot show
        (``LegalDocumentUnavailableError``) or one the buyer was shown in
        another version (``LegalDocumentChangedError``) refuses the order
        with nothing written but the version rows of the texts in force.
        """
        shown = ShownLegalDocumentsSerializer(data=request.data)
        shown.is_valid(raise_exception=True)
        return OrderLegalAcceptanceService.accept(
            request, shown=shown.validated_data["legal_documents"]
        )

    def _validate_and_create(
        self,
        request,
        *,
        agent_checkout: UUID | None,
        legal_acceptance: LegalAcceptance,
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
            pay_way = PayWayQuote.offered_pay_way(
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
            legal_acceptance=legal_acceptance,
        )

    def _create_order(
        self,
        request,
        pay_way: PayWay,
        validated_data: dict,
        *,
        agent_checkout: UUID | None,
        legal_acceptance: LegalAcceptance,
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
            CheckoutValidation.validate_shipping_address(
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

        # Step 5: Create order from cart
        order = CheckoutService.create_order_from_cart(
            cart=cart,
            shipping_address=shipping_address,
            pay_way=pay_way,
            user=user,
            loyalty_points_to_redeem=loyalty_points_to_redeem,
            gift_card_codes=validated_data.get("gift_card_codes"),
            meta_context=meta_context,
            ga4_context=validated_data.get("ga_4"),
            google_ads_context=validated_data.get("google_ads"),
            attribution=OrderAttributionService.input_from_request(
                request, validated_data.get("attribution")
            ),
            legal_acceptance=legal_acceptance,
            marketing_opt_out=validated_data["marketing_opt_out"],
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
        placed = AgentCheckout.order_for_agent_checkout(agent_checkout)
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
            # ``CheckoutOrderFields._assign_shipping_provider`` gives the order its carrier.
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
