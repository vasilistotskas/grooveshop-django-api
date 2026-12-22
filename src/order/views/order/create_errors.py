"""The answers of ``POST /order`` to a refused checkout.

The error contract of the endpoint lives here, apart from the orchestration of
``OrderCreateMixin.create``: each error the checkout raises on purpose and the
answer a client branches on (``error.type``, ``code``, the HTTP status).
"""

from __future__ import annotations

import logging

from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import (
    PermissionDenied,
    ValidationError,
)
from rest_framework.response import Response

from core.cache_backend import REDIS_UNAVAILABLE
from order.checkout.legal_acceptance import (
    LEGAL_DOCUMENT_CHANGED_DETAIL,
    LEGAL_DOCUMENT_UNAVAILABLE_DETAIL,
    LegalDocumentChangedError,
)
from order.enum.create_error import (
    CART_CHANGED_CODE,
    LEGAL_DOCUMENT_CHANGED_CODE,
    PAYMENT_IN_PROGRESS_CODE,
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
    PaymentInProgressError,
    PickupPointUnfitError,
    ProductNotFoundError,
    ShippingAddressRefusedError,
    StockReservationError,
    UnpaidOrderLimitError,
)
from order.serializers.quote import CheckoutQuoteSerializer
from order.views.order.payment import PAYMENT_IN_PROGRESS_RETRY_AFTER_SECONDS
from page_config.models import LegalDocumentUnavailableError
from shipping.api_errors import PickupPointCheckUnavailable
from shipping.exceptions import PickupPointCheckUnavailableError

logger = logging.getLogger(__name__)


def checkout_error_response(error: Exception) -> Response | None:
    """The answer to a checkout that raised *error*.

    Returns the ``Response`` of an error with a body of its own, raises the
    API exception (from *error*) of one that is answered by the API
    handler, and returns None for an error the endpoint does not know, which
    the caller re-raises. The checks run in order, a subclass before its
    parent: ``CartNotReadyError`` and the refusals under it come before
    ``InvalidOrderDataError``.
    """
    if isinstance(error, InsufficientStockError):
        logger.warning(
            "Insufficient stock for order creation: product_id=%s, available=%s, requested=%s",
            error.product_id,
            error.available,
            error.requested,
        )
        return Response(
            {
                "detail": _("Insufficient stock for product"),
                "error": {
                    "type": OrderCreateErrorType.INSUFFICIENT_STOCK,
                    "product_id": error.product_id,
                    "available": error.available,
                    "requested": error.requested,
                },
                "code": OrderCreateErrorType.INSUFFICIENT_STOCK,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(error, CartNotReadyError):
        # Before InvalidOrderDataError, which it subclasses. The
        # messages go out under ``cart`` for display; the client
        # branches on ``error.type``, never on their (translated) text.
        logger.warning("Cart not ready for checkout: %s", error)
        return Response(
            {
                "detail": _("The cart cannot be checked out."),
                "cart": error.errors,
                "error": {
                    "type": (
                        OrderCreateErrorType.INSUFFICIENT_STOCK
                        if error.insufficient_stock
                        else OrderCreateErrorType.CART_INVALID
                    ),
                },
                "code": OrderCreateErrorType.INSUFFICIENT_STOCK
                if error.insufficient_stock
                else OrderCreateErrorType.CART_INVALID,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(error, StockReservationError):
        # A hold lapsed or was consumed between the cart check and its
        # conversion to a sale — the checkout can simply be retried.
        logger.warning("Stock reservation unavailable: %s", error)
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

    if isinstance(error, ProductNotFoundError):
        # A product of the cart was deleted while its stock was being
        # taken: the cart is no longer one that can be checked out.
        logger.warning("Product vanished during checkout: %s", error)
        return Response(
            {
                "detail": _("The cart cannot be checked out."),
                "error": {"type": OrderCreateErrorType.CART_INVALID},
                "code": OrderCreateErrorType.CART_INVALID,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(error, PickupPointUnfitError):
        # Before InvalidOrderDataError, which it subclasses: the
        # locker is the shopper's choice to change, on its own field.
        raise ValidationError(
            {error.field: [error.message]}, code=error.code
        ) from error

    if isinstance(error, CartHasUnpaidOrderError):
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
        ) from error

    if isinstance(error, UnpaidOrderLimitError):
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
                    ).format(count=error.limit)
                ]
            },
            code="unpaid_order_limit",
        ) from error

    if isinstance(error, ShippingAddressRefusedError):
        # Before InvalidOrderDataError, which it subclasses: both the
        # view's pre-check and the locked re-check in
        # ``create_order_from_cart`` raise this error so they share one
        # response mapping.
        logger.warning(
            "Shipping address refused at order creation: fields=%s",
            sorted(error.field_errors),
        )
        raise ValidationError(error.field_errors, code=error.code) from error

    if isinstance(error, InvalidOrderDataError):
        logger.warning("Invalid order data: %s", error)
        error_response = {
            "detail": _("Invalid order data"),
            "error": {
                "type": OrderCreateErrorType.INVALID_ORDER_DATA,
            },
            "code": OrderCreateErrorType.INVALID_ORDER_DATA,
        }
        if error.field_errors:
            error_response["field_errors"] = error.field_errors
        return Response(
            error_response,
            status=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(error, InvalidCouponError):
        logger.warning(
            "Coupon refused at order creation: code=%s reason=%s",
            error.code,
            error.reason,
        )
        return Response(
            {
                "detail": _("The coupon code can no longer be used."),
                "error": {
                    "type": OrderCreateErrorType.INVALID_COUPON,
                    "code": error.code,
                    "reason": error.reason,
                },
                "code": OrderCreateErrorType.INVALID_COUPON,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(error, OrderTotalChangedError):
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
                    "quote": CheckoutQuoteSerializer(error.quote).data,
                },
                "code": TOTAL_CHANGED_CODE,
            },
            status=status.HTTP_409_CONFLICT,
        )

    if isinstance(error, OrderCartChangedError):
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
                    "quote": CheckoutQuoteSerializer(error.quote).data,
                },
                "code": CART_CHANGED_CODE,
            },
            status=status.HTTP_409_CONFLICT,
        )

    if isinstance(error, PaymentInProgressError):
        # Nothing was created, and the cart's earlier order is as it was.
        # The sentence is the one the storefront shows: it must hold for a
        # paid order and for one whose provider could not be read alike.
        logger.warning("Order refused: %s", error)
        response = Response(
            {
                "detail": _(
                    "An earlier order from this cart may already be paid, "
                    "so no new order was placed. If you paid, wait for its "
                    "confirmation. If you did not, try again in a few "
                    "minutes, or contact the store."
                ),
                "error": {"type": OrderCreateErrorType.INVALID_ORDER_DATA},
                "code": PAYMENT_IN_PROGRESS_CODE,
            },
            status=status.HTTP_409_CONFLICT,
        )
        response["Retry-After"] = str(PAYMENT_IN_PROGRESS_RETRY_AFTER_SECONDS)
        return response

    if isinstance(error, LegalDocumentUnavailableError):
        # A store fault, not the buyer's: the checkout linked a page
        # with no published text in this language, so nothing could
        # be accepted. Logged as an error so the store gets fixed.
        logger.error(
            "Order refused: legal page %r has no published text in %r",
            error.slug,
            error.language_code,
        )
        return Response(
            {
                "detail": LEGAL_DOCUMENT_UNAVAILABLE_DETAIL,
                "error": {
                    "type": OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE,
                    "document": error.slug,
                },
                "code": OrderCreateErrorType.LEGAL_DOCUMENT_UNAVAILABLE,
            },
            status=status.HTTP_409_CONFLICT,
        )

    if isinstance(error, LegalDocumentChangedError):
        # Nothing was created: the order would have recorded a text its
        # buyer never read. The client shows the texts again and asks
        # again. ``error.type`` stays ``invalid_order_data``
        # (``LEGAL_DOCUMENT_CHANGED_CODE``).
        return Response(
            {
                "detail": LEGAL_DOCUMENT_CHANGED_DETAIL,
                "error": {
                    "type": OrderCreateErrorType.INVALID_ORDER_DATA,
                    "documents": list(error.documents),
                },
                "code": LEGAL_DOCUMENT_CHANGED_CODE,
            },
            status=status.HTTP_409_CONFLICT,
        )

    if isinstance(error, InvalidGiftCardError):
        logger.warning(
            "Gift card refused at order creation: reason=%s", error.reason
        )
        return Response(
            {
                "detail": _("The gift card cannot be used."),
                "error": {
                    "type": OrderCreateErrorType.INVALID_GIFT_CARD,
                    "reason": error.reason,
                },
                "code": OrderCreateErrorType.INVALID_GIFT_CARD,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if isinstance(error, ValidationError):
        logger.warning("Validation error: %s", error)
        # Re-raised so the API handler adds code and fields.
        return None

    if isinstance(error, PickupPointCheckUnavailableError):
        # Our cache is down, not the shopper's point wrong: a 503 with
        # Retry-After and no field (logged by ``pickup_point_address``).
        raise PickupPointCheckUnavailable() from error

    if isinstance(error, REDIS_UNAVAILABLE):
        # Any other cache-held bound that fails closed: the strict-cache
        # middleware answers it with its coded 503, never a 500.
        return None

    if isinstance(error, PermissionDenied):
        return Response(
            {
                "detail": _(
                    "You do not have permission to perform this action."
                ),
                "code": "permission_denied",
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    return None
