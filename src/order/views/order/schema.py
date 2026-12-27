from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
)

from cart.agent_token import CART_TOKEN_PARAMETER
from cart.serializers.cart import CartLineLimitErrorSerializer
from cart.views.cart_schema import GUEST_CART_HEADERS
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    build_language_parameter,
)
from core.api.serializers import ErrorResponseSerializer
from order.serializers.invoice import InvoiceDownloadResponseSerializer
from order.serializers.order import OrderLookupSerializer, OrderSerializer
from order.serializers.order_actions import (
    AddTrackingSerializer,
    CancelOrderRequestSerializer,
    CreateCheckoutSessionRequestSerializer,
    CreateCheckoutSessionResponseSerializer,
    OrderCancelErrorSerializer,
    PaymentProviderErrorSerializer,
    PaymentStatusResponseSerializer,
    ReorderResponseSerializer,
    ShipmentCancelRequestSerializer,
    UpdateStatusSerializer,
)
from order.serializers.order_create import (
    OrderCreateErrorSerializer,
    OrderCreateFromCartSerializer,
)
from order.serializers.order_detail import (
    OrderDetailSerializer,
    OrderTrackingSerializer,
)
from order.serializers.order_write import OrderWriteSerializer

# The pk-addressed actions a guest may call on their own order. A guest
# proves ownership with the order's uuid in ``?uuid=``
# (``check_object_permissions``), so each one declares it.
GUEST_UUID_QUERY_ACTIONS = frozenset(
    {
        "cancel",
        "payment_status",
        "create_checkout_session",
        "invoice",
        "invoice_download",
        "specimen_download",
    }
)
GUEST_ORDER_UUID_PARAMETER = OpenApiParameter(
    name="uuid",
    location=OpenApiParameter.QUERY,
    required=False,
    type=OpenApiTypes.UUID,
    description=_(
        "The order's UUID. Required when the order belongs to a guest "
        "(no account); ignored for signed-in owners and store staff."
    ),
)

#: On the 409 of an order refused with ``payment_in_progress`` alone
#: (``PAYMENT_IN_PROGRESS_RETRY_AFTER_SECONDS``): its other 409s carry none.
RETRY_AFTER_RESPONSE_HEADER = OpenApiParameter(
    name="Retry-After",
    type=OpenApiTypes.INT,
    location=OpenApiParameter.HEADER,
    response=[409],
    required=False,
    description=(
        "Seconds to wait before trying again. Sent with the code "
        "payment_in_progress."
    ),
)

serializers_config: SerializersConfig = {
    "list": ActionConfig(response=OrderSerializer),
    "retrieve": ActionConfig(response=OrderDetailSerializer),
    "create": ActionConfig(
        request=OrderCreateFromCartSerializer,
        response=OrderDetailSerializer,
        responses={
            400: OrderCreateErrorSerializer,
            409: OrderCreateErrorSerializer,
            503: ErrorResponseSerializer,
        },
        description=_(
            "Place an order from the cart named by the X-Cart-Id header. "
            "Open to guests: no sign-in is required, and a signed-in "
            "shopper orders from their own cart."
        ),
        parameters=[
            build_language_parameter(True),
            *GUEST_CART_HEADERS,
            RETRY_AFTER_RESPONSE_HEADER,
        ],
    ),
    "update": ActionConfig(
        request=OrderWriteSerializer, response=OrderDetailSerializer
    ),
    "partial_update": ActionConfig(
        request=OrderWriteSerializer, response=OrderDetailSerializer
    ),
    "destroy": ActionConfig(
        responses={409: ErrorResponseSerializer},
        description=_(
            "Delete an order: it is no longer listed or opened, and nothing "
            "of it is canceled, refunded or put back in stock. 409 "
            "order_has_voucher: a courier has a voucher of the order or may "
            "still issue one, and the detail says what to do first."
        ),
    ),
    "retrieve_by_uuid": ActionConfig(
        response=OrderDetailSerializer,
        operation_id="retrieveOrderByUuid",
        summary=_("Retrieve an order by UUID"),
        description=_(
            "Get detailed information about a specific order using its UUID"
        ),
        tags=["Orders"],
    ),
    "lookup": ActionConfig(
        request=OrderLookupSerializer,
        response=OrderTrackingSerializer,
        responses={
            401: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
        },
        operation_id="lookupOrder",
        summary=_("Look up an order by its number"),
        description=_(
            "Where an order stands, opened by its number and the email it "
            "was placed with, for an order served as a guest's and for as "
            "long as a guest's link opens it. A signed-in shopper's "
            "X-Cart-Token opens their own orders without the email. Every "
            "number and email that open nothing answer the same 404."
        ),
        tags=["Orders"],
        parameters=[CART_TOKEN_PARAMETER],
    ),
    "cancel": ActionConfig(
        request=CancelOrderRequestSerializer,
        response=OrderDetailSerializer,
        responses={
            400: OrderCancelErrorSerializer,
            503: OrderCancelErrorSerializer,
        },
        operation_id="cancelOrder",
        summary=_("Cancel an order"),
        description=_("Cancel an existing order and restore product stock"),
        parameters=[GUEST_ORDER_UUID_PARAMETER],
        tags=["Orders"],
    ),
    "my_orders": ActionConfig(
        response=OrderSerializer,
        many=True,
        operation_id="listMyOrders",
        summary=_("List current user's orders"),
        description=_("Returns a list of the authenticated user's orders"),
        tags=["Orders"],
    ),
    "add_tracking": ActionConfig(
        request=AddTrackingSerializer,
        response=OrderDetailSerializer,
        operation_id="addOrderTracking",
        summary=_("Add tracking information to an order"),
        description=_("Add tracking information to an existing order"),
        tags=["Orders"],
    ),
    "update_status": ActionConfig(
        request=UpdateStatusSerializer,
        response=OrderDetailSerializer,
        responses={409: ErrorResponseSerializer},
        operation_id="updateOrderStatus",
        summary=_("Update the status of an order"),
        description=_(
            "Update the status of an existing order. CANCELED is refused: "
            "cancel an order through its cancel action. 409 "
            "refund_outstanding: refund its payment first. 409 "
            "voucher_request_waiting: the order's courier voucher is still to "
            "come, and none is requested once it is shipped; wait for it, or "
            "send dropVoucherRequest."
        ),
        tags=["Orders"],
    ),
    "create_checkout_session": ActionConfig(
        request=CreateCheckoutSessionRequestSerializer,
        response=CreateCheckoutSessionResponseSerializer,
        responses={
            400: PaymentProviderErrorSerializer,
            409: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
        operation_id="createOrderCheckoutSession",
        summary=_("Create a hosted checkout session for an order"),
        description=_(
            "The order's hosted payment link (Stripe or Viva Wallet). "
            "While a link of the order can still be paid it is returned "
            "again, with its own expiry, and successUrl and cancelUrl are "
            "those it was opened with; only when none can be paid is a new "
            "one opened. 409 payment_in_progress: a payment was made and "
            "is being confirmed, so no link is opened; read the order "
            "again after Retry-After. 503 payment_provider_unavailable: "
            "the provider cannot say whether a link is still payable; try "
            "again after Retry-After."
        ),
        parameters=[GUEST_ORDER_UUID_PARAMETER],
        tags=["Orders"],
    ),
    "payment_status": ActionConfig(
        response=PaymentStatusResponseSerializer,
        # The provider could not be asked; nothing was recorded.
        responses={503: ErrorResponseSerializer},
        operation_id="getOrderPaymentStatus",
        summary=_("Get payment status for an order"),
        description=_(
            "Retrieve the current payment status from the payment provider. "
            "This fetches the latest status directly from Stripe/PayPal."
        ),
        parameters=[GUEST_ORDER_UUID_PARAMETER],
        tags=["Orders"],
    ),
    "reorder": ActionConfig(
        response=ReorderResponseSerializer,
        responses={400: CartLineLimitErrorSerializer},
        operation_id="reorderOrder",
        summary=_("Reorder the items from a past order"),
        description=_(
            "Copy each item from a past order back into the authenticated "
            "user's active cart. Items whose products are inactive or out "
            "of stock are returned in skipped_items; quantities are capped "
            "at current stock. When the cart has no room for one of the "
            "order's new products (``cart_line_limit``), nothing is added."
        ),
        tags=["Orders"],
    ),
    "invoice": ActionConfig(
        response=InvoiceDownloadResponseSerializer,
        operation_id="retrieveOrderInvoice",
        summary=_("Get receipt download metadata for an order"),
        description=_(
            "Return the order's retail receipt metadata and an absolute "
            "URL to the streaming download endpoint (``/order/{id}/"
            "invoice/download``). The URL is gated by the same permission "
            "check as this metadata endpoint (the order's owner, store "
            "staff, or a guest holding the order's UUID) — no raw storage "
            "URLs are exposed to the client. 404 unless the receipt is "
            "registered with AADE (myDATA): none issued yet, pending, "
            "rejected or cancelled, or a store that issues its receipts "
            "outside the platform."
        ),
        parameters=[GUEST_ORDER_UUID_PARAMETER],
        tags=["Orders"],
    ),
    "invoice_download": ActionConfig(
        # ``200: None`` would declare a 200 with no body for a PDF stream.
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_("Receipt unavailable"),
            ),
        },
        operation_id="downloadOrderInvoice",
        summary=_("Download the receipt PDF"),
        description=_(
            "Streams the retail receipt PDF through Django auth, from the "
            "configured storage (S3 in production, the filesystem in "
            "development), so the storage URL is never exposed to the "
            "client. 404 unless the receipt is registered with AADE "
            "(myDATA). Same access check as the metadata endpoint."
        ),
        parameters=[GUEST_ORDER_UUID_PARAMETER],
        tags=["Orders"],
    ),
    "specimen_download": ActionConfig(
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_(
                    "Not the order's owner, and no matching order UUID was given."
                ),
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_("Specimen unavailable"),
            ),
        },
        operation_id="downloadOrderSpecimenReceipt",
        summary=_("Download the specimen receipt PDF"),
        description=_(
            "Renders, on demand, a watermarked specimen of the order's "
            "retail receipt: the same document with no number, no QR code "
            "and no tax standing. Demo stores only, for an order a receipt "
            "is issued for (shipped onwards); 404 when no specimen is "
            "available. Nothing is stored and nothing is sent to myDATA. "
            "Open to the order's owner, store staff, and the guest who "
            "holds the order's UUID (``?uuid=``)."
        ),
        parameters=[GUEST_ORDER_UUID_PARAMETER],
        tags=["Orders"],
    ),
    "shipment_label": ActionConfig(
        # Streams application/pdf. Declaring OrderDetailSerializer here
        # put a JSON 200 in schema.yml, so the generated storefront
        # client expected a body it never receives. The (status,
        # media_type) key is what makes the schema say application/pdf
        # instead of inheriting the view's JSON renderer — verified
        # against the generated output, not assumed.
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
        operation_id="getShipmentLabelForOrder",
        summary=_("Download the carrier label PDF for an order"),
        description=_(
            "Provider-agnostic label download. Looks up the order's "
            "shipping provider and dispatches to the matching carrier "
            "adapter via the shipping registry — frontends can call "
            "the same endpoint regardless of which courier is "
            "fulfilling the order."
        ),
        tags=["Orders"],
    ),
    "shipment_cancel": ActionConfig(
        request=ShipmentCancelRequestSerializer,
        response=OrderDetailSerializer,
        operation_id="cancelShipmentForOrder",
        summary=_("Cancel the carrier shipment for an order"),
        description=_(
            "Admin-only. Provider-agnostic cancellation: looks up the "
            "order's shipping provider and dispatches to the carrier "
            "adapter. The provider's own rules apply (BoxNow only "
            "cancels parcels in NEW state; ACS only cancels vouchers "
            "not yet finalised in a pickup list)."
        ),
        tags=["Orders"],
        responses={
            409: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
    ),
}
