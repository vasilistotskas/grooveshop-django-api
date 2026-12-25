from __future__ import annotations

import logging
from typing import Any

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    OpenApiParameter,
    PolymorphicProxySerializer,
    extend_schema,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import (
    NotFound,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.serializers import Serializer

from core.api.throttling import AnonIpRateThrottle, UserBudgetThrottle
from core.api.views import BaseModelViewSet
from giftcard.models import GiftCardPurchase
from order.enum.create_error import PAYMENT_IN_PROGRESS_CODE
from order.enum.payment_start import PaymentRefusal
from order.enum.status import (
    SETTLED_PAYMENT_STATUSES,
)
from order.exceptions import (
    CheckoutSessionFailedError,
    OrderChangedDuringPaymentError,
    OrderHasNoPaymentError,
    OrderNotPayableError,
    PaymentInProgressError,
    PaymentMethodNotOnlineError,
    PaymentStatusUnavailableError,
    PaymentWindowExpiredError,
    PayWayUnavailableError,
)
from order.models.order import Order
from order.payments import settlement
from order.payments.payment_poll import PaymentPollService
from order.payments.start import PaymentStartService
from order.payments.viva_provider import VivaWalletPaymentProvider
from order.serializers.order_actions import (
    VivaReturnGiftCardPurchaseResponseSerializer,
    VivaReturnOrderResponseSerializer,
)
from order.throttles import (
    PaymentAttemptAnonThrottle,
    PaymentAttemptThrottle,
    VivaReturnThrottle,
)
from order.webhooks.viva.tenants import viva_order_code_q
from tenant.membership import owns_rows_here

logger = logging.getLogger(__name__)

# When a client asks again after ``payment_in_progress``: the provider's
# webhook settles a paid order within seconds.
PAYMENT_IN_PROGRESS_RETRY_AFTER_SECONDS = 10
# When a client asks again after ``payment_provider_unavailable``.
PAYMENT_PROVIDER_UNAVAILABLE_RETRY_AFTER_SECONDS = 30


def validated_response(serializer: Serializer) -> Response:
    """The response *serializer* validates.

    The data is the server's own, never the client's, so data that fails
    its serializer is a server error left to Django (a 500 with its
    traceback logged), not a 400 listing the fields to the client.
    """
    if not serializer.is_valid():
        raise RuntimeError(
            f"{type(serializer).__name__} refused the server's own "
            f"response data: {serializer.errors}"
        )
    return Response(serializer.validated_data)


# See OrderCreateMixin: a comment, not a docstring.
class OrderPaymentMixin(BaseModelViewSet):
    def _refusal_response(self, refusal: PaymentRefusal) -> Response:
        """400 for a payment that cannot start. The gateway branches on
        ``order_not_payable`` and ``payment_window_expired``."""
        if refusal == PaymentRefusal.WINDOW_EXPIRED:
            return self._payment_window_expired()
        if refusal == PaymentRefusal.ALREADY_PAID:
            detail = _("This order has already been paid.")
        else:
            detail = _("This order is no longer open for payment.")
        return Response(
            {"detail": detail, "code": "order_not_payable"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    @staticmethod
    def _payment_in_progress() -> Response:
        """409: a payment of this order was made and is being confirmed.

        No link is opened: the buyer would pay twice. The client reads
        the order again after ``Retry-After`` seconds; the provider's
        webhook settles it.
        """
        response = Response(
            {
                "detail": _(
                    "A payment for this order was received and is being "
                    "confirmed. Do not pay again."
                ),
                "code": PAYMENT_IN_PROGRESS_CODE,
            },
            status=status.HTTP_409_CONFLICT,
        )
        response["Retry-After"] = str(PAYMENT_IN_PROGRESS_RETRY_AFTER_SECONDS)
        return response

    @staticmethod
    def _payment_provider_unavailable() -> Response:
        """503: the provider cannot say whether the order's link is still
        payable, so no new one is minted. Try again later."""
        response = Response(
            {
                "detail": _(
                    "The payment provider cannot be reached right now. "
                    "Try again in a moment."
                ),
                "code": "payment_provider_unavailable",
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
        response["Retry-After"] = str(
            PAYMENT_PROVIDER_UNAVAILABLE_RETRY_AFTER_SECONDS
        )
        return response

    @staticmethod
    def _payment_window_expired() -> Response:
        """400 for an order whose total payment window has run out.

        A new payment link never extends the stock hold past
        ``ORDER_ONLINE_PAYMENT_MAX_HOLD_MINUTES`` from the order's
        creation. The cart is kept while an order awaits its payment and a
        cancel leaves it alone, so the shopper starts again from it.
        """
        return Response(
            {
                "detail": _(
                    "The time to pay for this order has run out. Place a "
                    "new order from your cart."
                ),
                "code": "payment_window_expired",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    @staticmethod
    def _order_changed_during_payment() -> Response:
        """409 for a payment whose order changed during the provider call.

        The payment just opened is left unconfirmed: its client secret
        is not returned, so the customer can never be charged for it.
        """
        return Response(
            {
                "detail": _(
                    "This order changed while the payment was being "
                    "prepared. Reload it and try again."
                ),
                "code": "order_changed_during_payment",
            },
            status=status.HTTP_409_CONFLICT,
        )

    # Payment endpoints are expensive and abuse-prone (a Stripe or Viva
    # Wallet hosted checkout session). Stack the global anon/user caps
    # with tight per-IP / per-user burst throttles. Guest orders can hit these
    # via uuid query param, so both anon and user throttles are needed.
    @action(
        detail=True,
        methods=["POST"],
        throttle_classes=[
            AnonIpRateThrottle,
            UserBudgetThrottle,
            PaymentAttemptThrottle,
            PaymentAttemptAnonThrottle,
        ],
    )
    def create_checkout_session(self, request, *args, **kwargs):
        """Create a hosted checkout session for an order."""
        order = self.get_object()

        # The gates answer before the body is read: an order that cannot
        # be paid says so, whatever the body holds.
        try:
            provider = PaymentStartService.hosted_checkout_provider(order)
        except OrderNotPayableError as e:
            return self._refusal_response(e.refusal)
        except PaymentMethodNotOnlineError:
            return Response(
                {
                    "detail": _(
                        "This order is not configured for online payments."
                    ),
                    "code": "order_not_online_payment",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except PayWayUnavailableError:
            return Response(
                {
                    "detail": _(
                        "This payment method is not available for this store."
                    ),
                    "code": "pay_way_unavailable",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        validated_data = request_serializer.validated_data

        try:
            checkout = PaymentStartService.open_hosted_checkout(
                order,
                provider,
                success_url=validated_data["success_url"],
                cancel_url=validated_data["cancel_url"],
                customer_email=validated_data.get(
                    "customer_email", order.email
                ),
                description=validated_data.get(
                    "description", f"Payment for Order #{order.id}"
                ),
                # The account the provider's customer is linked to: only
                # one that owns rows here.
                subscriber_id=(
                    request.user.id
                    if request.user.is_authenticated
                    and owns_rows_here(request.user)
                    else None
                ),
            )
        except PaymentWindowExpiredError:
            return self._payment_window_expired()
        except PaymentInProgressError:
            return self._payment_in_progress()
        except PaymentStatusUnavailableError:
            return self._payment_provider_unavailable()
        except CheckoutSessionFailedError as e:
            return Response(
                {
                    "detail": _("Failed to create checkout session."),
                    "error": e.provider_error,
                    "code": "checkout_session_failed",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except OrderChangedDuringPaymentError:
            return self._order_changed_during_payment()

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            data={
                "session_id": checkout.session_id,
                "checkout_url": checkout.checkout_url,
                "status": checkout.status,
                "amount": str(checkout.amount.amount),
                "currency": str(checkout.amount.currency),
                "provider": checkout.provider,
                "expires_at": checkout.expires_at,
            }
        )
        return validated_response(response_serializer)

    @extend_schema(
        operation_id="vivaReturnLookup",
        tags=["Orders"],
        summary=_(
            "Look up an order from Viva Wallet's post-payment redirect params"
        ),
        description=_(
            "Viva's Smart Checkout redirects to a static success URL "
            "configured in the merchant portal and appends "
            "``?t=<transaction_id>&s=<order_code>&lang=..&eventId=<int>&eci=..`` "
            "(see developer.viva.com Smart Checkout integration). This "
            "endpoint translates those params into the order's UUID so "
            "the storefront can forward the customer to the canonical "
            "``/checkout/success/{uuid}`` route. ``t`` resolves via "
            "``payment_id`` (set by the webhook, may lag the redirect); "
            "``s`` resolves via the ``viva_order_codes`` recorded at "
            "session creation, so it works during the webhook race. "
            "Permission is open because both keys are unguessable "
            "Viva-generated identifiers and the response carries no PII "
            "— just the order's UUID, public id, status, and "
            "payment_status."
        ),
        parameters=[
            OpenApiParameter(
                name="t",
                location=OpenApiParameter.QUERY,
                required=False,
                description="Viva transaction_id (UUID).",
                type=str,
            ),
            OpenApiParameter(
                name="s",
                location=OpenApiParameter.QUERY,
                required=False,
                description="Viva order code (16-digit id of the payment order).",
                type=str,
            ),
        ],
        responses={
            200: PolymorphicProxySerializer(
                component_name="VivaReturnLookupResponse",
                # An explicit mapping: ``kind`` is an enum component, so
                # spectacular cannot read each branch's value from it.
                serializers={
                    "order": VivaReturnOrderResponseSerializer,
                    "gift_card_purchase": (
                        VivaReturnGiftCardPurchaseResponseSerializer
                    ),
                },
                resource_type_field_name="kind",
            ),
            400: None,
            404: None,
        },
    )
    @action(
        detail=False,
        methods=["GET"],
        permission_classes=[AllowAny],
        throttle_classes=[VivaReturnThrottle],
        url_path="viva_return",
    )
    def viva_return(self, request, *args, **kwargs):
        """Resolve Viva's post-payment redirect params to the order UUID.

        Per the Viva Smart Checkout docs, the redirect back to the
        merchant carries ``t`` (transaction id, UUID — may be absent on
        failed transactions), ``s`` (the 16-digit order code), ``lang``,
        ``eventId`` (an int32 Viva event code, e.g. 10051 = insufficient
        funds) and ``eci``. The customer's browser races the Viva
        webhook, so two lookup keys are tried:

        1. ``t`` → ``payment_id``: authoritative, but only populated
           once the webhook has fired (can lag by tens of seconds).
        2. ``s`` → ``metadata.viva_order_codes``: every code this
           order has issued, recorded at session creation, so it
           resolves during the webhook race window — and a shopper
           who pays on an earlier session still resolves.

        An order still unpaid is then settled from Viva itself
        (``_settle_viva_return``): the webhook may be late or lost, and
        the buyer is back because they paid.

        ``eventId`` is deliberately NOT a lookup key — an earlier
        revision assumed it echoed ``merchantTrns`` (our order UUID),
        but Viva sends an integer event code there, so that fallback
        could never match.
        """
        transaction_id = request.query_params.get("t", "").strip()
        order_code = request.query_params.get("s", "").strip()
        if not transaction_id and not order_code:
            return Response(
                {
                    "detail": _(
                        "Missing transaction id (t) or order code (s)."
                    ),
                    "code": "transaction_id_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Use ``.values(...)`` rather than ``.only(...)`` because the
        # Order model's ``__init__`` lazy-loads ``_original_tracking_number``
        # from any deferred attribute access and recurses indefinitely
        # under DRF's serialization path (``docs/order/invariants.md``).
        value_fields = (
            "id",
            "uuid",
            "status",
            "payment_status",
            "metadata",
        )
        row = None
        resolved_via = None
        if transaction_id:
            row = (
                Order.objects.filter(
                    payment_id=transaction_id, payment_method="viva_wallet"
                )
                .values(*value_fields)
                .first()
            )
            if row is not None:
                resolved_via = "transaction_id"

        if row is None and order_code:
            row = (
                Order.objects.filter(viva_order_code_q(order_code))
                .values(*value_fields)
                .first()
            )
            if row is not None:
                resolved_via = "order_code"

        if row is None:
            logger.warning(
                "Viva return lookup found no order",
                extra={
                    "transaction_id": transaction_id,
                    "order_code": order_code,
                },
            )
            # Gift-card purchases share the same static Smart Checkout
            # return URL but are not orders — their Viva orderCode
            # lives on ``GiftCardPurchase.payment_id``. Resolve them so
            # the storefront can route the buyer to the gift-card
            # confirmation instead of a dead order lookup.
            if order_code:
                purchase = (
                    GiftCardPurchase.objects.filter(
                        payment_id=order_code,
                        provider_code="viva_wallet",
                    )
                    .values("uuid", "status")
                    .first()
                )
                if purchase is not None:
                    logger.info(
                        "Viva return lookup resolved gift card purchase",
                        extra={
                            "purchase_uuid": str(purchase["uuid"]),
                            "purchase_status": str(purchase["status"]),
                        },
                    )
                    return Response(
                        {
                            "kind": "gift_card_purchase",
                            "purchaseUuid": str(purchase["uuid"]),
                            "purchaseStatus": str(purchase["status"]),
                        }
                    )

            raise NotFound(
                _("No order found for transaction id {t}").format(
                    t=transaction_id or order_code
                ),
                code="order_not_found",
            )

        if row["payment_status"] not in SETTLED_PAYMENT_STATUSES:
            row = self._settle_viva_return(row, value_fields)

        logger.info(
            "Viva return lookup resolved order",
            extra={
                "order_id": row["id"],
                "resolved_via": resolved_via,
                "payment_status": str(row["payment_status"]),
            },
        )

        return Response(
            {
                "kind": "order",
                "id": row["id"],
                "uuid": str(row["uuid"]),
                "status": str(row["status"]),
                "paymentStatus": str(row["payment_status"]),
            }
        )

    @staticmethod
    def _settle_viva_return(
        row: dict[str, Any], value_fields: tuple[str, ...]
    ) -> dict[str, Any]:
        """*row* once the payments Viva took for its order are settled.

        The buyer is back from Viva's hosted page, which sends them here
        after they paid: a payment Viva took is settled now, by the code
        its webhook runs (``settle_landed_payment``), so the success page
        shows the order paid whether or not that webhook has landed, and
        the webhook changes nothing when it does. A store without Viva
        credentials, or a Viva that cannot be read, leaves the order as it
        is for the webhook or the sweep.
        """
        if not VivaWalletPaymentProvider.is_configured_for_tenant():
            return row
        order = Order.objects.get(pk=row["id"])
        try:
            settlement.settle_landed_payment(
                order, VivaWalletPaymentProvider.code
            )
        except PaymentStatusUnavailableError:
            logger.warning(
                "Viva return could not read the payments of order %s",
                order.id,
            )
            return row
        return (
            Order.objects.filter(pk=row["id"]).values(*value_fields).first()
            or row
        )

    @action(detail=True, methods=["GET"])
    def payment_status(self, request, *args, **kwargs):
        """Get current payment status from payment provider."""
        order = self.get_object()

        try:
            payment_status_enum, status_data = (
                PaymentPollService.get_payment_status(order)
            )

            response_data = {"status": payment_status_enum.value, **status_data}

            response_serializer_class = self.get_response_serializer()
            response_serializer = response_serializer_class(data=response_data)
            return validated_response(response_serializer)

        except PaymentStatusUnavailableError:
            # Not a payment outcome: the order keeps its state and the
            # caller asks again later. The provider logged the cause.
            return Response(
                {
                    "detail": _(
                        "The payment provider could not be reached. "
                        "Try again in a moment."
                    ),
                    "code": "payment_provider_unavailable",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except (ValueError, OrderHasNoPaymentError) as e:
            logger.warning(
                "Payment status error for order %s: %s",
                order.id,
                e,
            )
            return Response(
                {
                    "detail": _("Unable to retrieve payment status."),
                    "code": "payment_status_unavailable",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
