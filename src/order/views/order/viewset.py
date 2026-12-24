from __future__ import annotations

import logging

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    extend_schema_view,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import (
    NotAuthenticated,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from cart.agent_token import resolve_cart_token
from core.api.action_config import (
    create_schema_view_config,
)
from core.api.permissions import (
    IsOwnerOrAdmin,
    IsOwnerOrAdminOrGuest,
    StoreStaffChangePermission,
    StoreStaffModelPermissions,
)
from core.api.serializers import ErrorResponseSerializer
from core.api.views import BaseModelViewSet
from core.cart_id import cart_token_from_request
from core.filters.camel_case_ordering import ActionOrdering
from giftcard.throttles import gift_card_code_throttles
from order.checkout.attribution_service import OrderAttributionService
from order.enum.cancel_error import OrderCancelErrorType
from order.exceptions import (
    CourierUnreachableError,
    OrderCancellationError,
    ParcelWithCourierError,
)
from order.filters import OrderFilter
from order.lifecycle.cancel import OrderCancellation
from order.lifecycle.reorder import OrderReorder
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.throttles import (
    OrderCreateAnonThrottle,
    OrderCreateThrottle,
    OrderLookupThrottle,
)
from order.views.order.create import OrderCreateMixin
from order.views.order.fulfilment import OrderFulfilmentMixin
from order.views.order.payment import OrderPaymentMixin
from order.views.order.schema import (
    GUEST_UUID_QUERY_ACTIONS,
    serializers_config,
)
from tenant.membership import is_store_staff
from tenant.permissions import IsCartEnabled, IsCatalogueEnabled

logger = logging.getLogger(__name__)


@extend_schema_view(
    **create_schema_view_config(
        model_class=Order,
        display_config={"tag": "Orders"},
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
    ),
)
class OrderViewSet(
    OrderCreateMixin,
    OrderPaymentMixin,
    OrderFulfilmentMixin,
    BaseModelViewSet,
):
    staff_actions = frozenset(
        {
            "list",
            "retrieve",
            "update",
            "partial_update",
            "retrieve_by_uuid",
            "cancel",
            "payment_status",
            "create_checkout_session",
            "invoice",
            "invoice_download",
            "specimen_download",
            "shipment_label",
        }
    )
    queryset = Order.objects.all()
    serializers_config = serializers_config

    filterset_class = OrderFilter
    ordering_fields = [
        "id",
        "created_at",
        "updated_at",
        "status",
        "status_updated_at",
        "amount_due",
        "shipping_price",
        "payment_status",
        "user__first_name",
        "user__last_name",
    ]
    ordering = ["-created_at"]
    # ``my_orders`` lists the same model through ``filter_queryset``, so
    # it keeps the full contract; an extra action sorts nothing unless
    # it says so (``core.filters.camel_case_ordering.ordering_for``).
    action_ordering = {
        "my_orders": ActionOrdering(
            fields=tuple(ordering_fields), default=tuple(ordering)
        ),
    }
    search_fields = [
        "user__email",
        "user__username",
        "user__first_name",
        "user__last_name",
        "first_name",
        "last_name",
        "email",
        "phone",
        "city",
        "street",
        "zipcode",
        "tracking_number",
        "payment_id",
    ]

    def get_queryset(self):
        """
        Return optimized queryset based on action.

        Uses Order.objects.for_list() for list views and
        Order.objects.for_detail() for detail views to avoid N+1 queries.

        Non-staff users on the list action only see their own orders to
        prevent IDOR enumeration of all orders.
        """
        if self.action == "list":
            qs = Order.objects.for_list()
            if not is_store_staff(self.request.user):
                qs = qs.filter(user=self.request.user)
            return qs
        elif self.action == "my_orders":
            return Order.objects.for_list()
        return Order.objects.for_detail()

    def get_permissions(self):
        owner_or_admin_actions = {
            "list",
            "retrieve",
            "update",
            "partial_update",
            "my_orders",
            "reorder",
            "shipment_label",
        }
        guest_allowed_actions = {"retrieve_by_uuid", *GUEST_UUID_QUERY_ACTIONS}
        admin_only_actions = {
            "destroy",
            "add_tracking",
            "update_status",
            "shipment_cancel",
        }
        # ``viva_return`` is the Viva Wallet hosted-checkout callback
        # — anonymous by design (lookup keys ``t`` and ``eventId`` are
        # both unguessable UUIDs, and the response is intentionally
        # minimal: id/uuid/status/paymentStatus, no PII).
        # ``lookup`` authorizes in the action itself: the email the order
        # was placed with, or the cart token of its owner.
        public_actions = {"viva_return", "lookup"}

        if self.action in owner_or_admin_actions:
            self.permission_classes = [IsOwnerOrAdmin]
        elif self.action in guest_allowed_actions:
            self.permission_classes = [IsOwnerOrAdminOrGuest]
        elif self.action == "destroy":
            # DELETE maps to delete_order — ADMIN/OWNER hold it, STAFF
            # deliberately does not ("delete is the irreversible
            # action", tenant.role_scopes).
            self.permission_classes = [StoreStaffModelPermissions]
        elif self.action in admin_only_actions:
            # Custom operational actions are POSTs, which
            # DjangoModelPermissions would map to add_order — but a
            # refund, a tracking update or a carrier cancel is not
            # "adding an order", it is CHANGING one. change_order is
            # what STAFF's role text grants, so these stay available to
            # the people who run the store day to day.
            self.permission_classes = [StoreStaffChangePermission]
        elif self.action == "create":
            # Placing an order is the cart: a store that takes none
            # refuses it. Reading and paying the orders it already has
            # (the branches above, and ``viva_return`` below) stays open.
            self.permission_classes = [IsCatalogueEnabled, IsCartEnabled]
        elif self.action in public_actions:
            self.permission_classes = [AllowAny]
        else:
            # Any future unclassified action: staff surface,
            # method-mapped. (``list`` does NOT reach here — it is in
            # owner_or_admin_actions above.)
            self.permission_classes = [StoreStaffModelPermissions]

        return super().get_permissions()

    def check_object_permissions(self, request, obj):
        if is_store_staff(request.user):
            super().check_object_permissions(request, obj)
            return

        # A guest's order, or any order of a store that signs no
        # shopper in: opened with its uuid, never by a sign-in.
        if obj.served_as_guest:
            if self.action not in {
                "retrieve_by_uuid",
                *GUEST_UUID_QUERY_ACTIONS,
            }:
                raise PermissionDenied(
                    _("Guest orders can only be accessed via UUID."),
                    code="guest_order_requires_uuid",
                )
            # The path param (order/uuid/<uuid>) is authoritative where
            # present — the pk-addressed payment/cancel actions supply
            # the uuid via ?uuid= instead.
            request_uuid = self.kwargs.get("uuid") or request.query_params.get(
                "uuid"
            )
            if not obj.opens_for_guest(request_uuid):
                raise PermissionDenied(
                    _("This order link is not valid or has expired."),
                    code="guest_order_requires_uuid",
                )
            return

        if request.user and request.user.is_authenticated:
            if obj.user_id != request.user.id:
                raise PermissionDenied(
                    _("You do not have permission to access this order."),
                    code="order_access_denied",
                )
            super().check_object_permissions(request, obj)
            return

        raise PermissionDenied(
            _("You do not have permission to access this order."),
            code="order_access_denied",
        )

    def get_object(self):
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        order_id: str = self.kwargs[lookup_url_kwarg]

        try:
            # No UUID branch: every route in src/order/urls.py binds
            # ``<int:pk>``, so a UUID string can never reach this lookup.
            # Guest access by UUID is its own route (retrieve_by_uuid).
            obj = OrderLifecycleService.get_order_by_id(int(order_id))
            self.check_object_permissions(self.request, obj)
            return obj
        except Order.DoesNotExist as e:
            raise NotFound(
                _("Order with ID {order_id} not found").format(
                    order_id=order_id
                ),
                code="order_not_found",
            ) from e

    def get_throttles(self):
        # Guest checkout is AllowAny, and creating an order moves stock,
        # can mint a courier voucher and can open a provider payment
        # session. The global anon/user budgets are day-scale ceilings
        # and do not bound a burst, so this action carries its own.
        if self.action == "create":
            return [
                # An order refused for its gift card, or for its total,
                # says what the card is worth.
                *gift_card_code_throttles(
                    self.request, self.get_request_serializer()
                ),
                OrderCreateThrottle(),
                OrderCreateAnonThrottle(),
                *super().get_throttles(),
            ]
        if self.action == "lookup":
            # A number and an email that open an order say that this
            # person ordered here: an existence oracle, budgeted tightly.
            return [OrderLookupThrottle(), *super().get_throttles()]
        return super().get_throttles()

    @action(detail=True, methods=["GET"])
    def retrieve_by_uuid(self, request, *args, **kwargs):
        """Retrieve an order by UUID."""
        uuid_str = kwargs.get("uuid")
        if not uuid_str:
            raise NotFound(
                _("UUID parameter is required"), code="uuid_required"
            )

        try:
            order = OrderLifecycleService.get_order_by_uuid(uuid_str)
        except Order.DoesNotExist as e:
            raise NotFound(
                _("Order with UUID {uuid} not found").format(uuid=uuid_str),
                code="order_not_found",
            ) from e

        self.check_object_permissions(request, order)
        response_serializer_class = self.get_response_serializer()
        serializer = response_serializer_class(order)
        return Response(serializer.data)

    @action(detail=False, methods=["POST"])
    def lookup(self, request, *args, **kwargs):
        """An order opened by its number, for a shopper tracking it.

        The email it was placed with opens an order served as a guest's
        (``Order.opens_by_email``); a cart token opens its owner's orders
        (``cart.agent_token``: an unknown, expired or revoked one is a
        401, so the storefront mints another). Anything else, a number
        that names no order included, is the same 404.
        """
        token = cart_token_from_request(request)
        owner_id = resolve_cart_token(token).user_id if token else None
        request_serializer = self.get_request_serializer()(
            data=request.data, context={"has_owner": owner_id is not None}
        )
        request_serializer.is_valid(raise_exception=True)
        order_id = request_serializer.validated_data["order_id"]
        email = request_serializer.validated_data.get("email")

        order = Order.objects.for_tracking().filter(pk=order_id).first()
        if order is None or not (
            (owner_id is not None and order.user_id == owner_id)
            or (email is not None and order.opens_by_email(email))
        ):
            raise NotFound(
                _("No order with that number opens with these details."),
                code="order_not_found",
            )
        return Response(self.get_response_serializer()(order).data)

    @action(detail=True, methods=["POST"])
    def cancel(self, request, *args, **kwargs):
        """Cancel an order and optionally process refund."""
        order = self.get_object()

        user = request.user

        # Who may cancel is decided by ``get_object`` above
        # (``check_object_permissions``): staff, the owner, or a guest who
        # holds the order's uuid. Store staff cancel and refund regardless.
        is_admin = is_store_staff(user)

        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        validated_data = request_serializer.validated_data
        cancellation_reason = validated_data.get("reason", "")
        should_refund = validated_data.get("refund_payment", True)

        try:
            canceled_order, refund_info = OrderCancellation.cancel_order(
                order=order,
                reason=cancellation_reason,
                refund_payment=should_refund,
                canceled_by=user.id if user and user.is_authenticated else None,
                # Store staff cancel and refund regardless; everyone else
                # (the owner, a guest holding the order's uuid) is held to
                # the courier's answer first.
                customer_initiated=not is_admin,
            )

            response_serializer_class = self.get_response_serializer()
            serializer = response_serializer_class(
                canceled_order, context={"request": request}
            )
            response_data = serializer.data

            if refund_info:
                response_data["refund_info"] = refund_info

            return Response(response_data)

        except CourierUnreachableError as e:
            # Before OrderCancellationError, which it subclasses. A 503:
            # the courier, not the request, is at fault, and the same
            # request may succeed later.
            logger.warning(
                "Order %s cancel stopped: the courier gave no answer",
                order.id,
            )
            return Response(
                {
                    "detail": e.reason,
                    "error": {
                        "type": OrderCancelErrorType.COURIER_UNREACHABLE,
                    },
                    "code": OrderCancelErrorType.COURIER_UNREACHABLE,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ParcelWithCourierError as e:
            # Before OrderCancellationError, which it subclasses. The
            # client branches on ``error.type``, never on ``detail``,
            # which is in the request's language.
            logger.warning(
                "Order %s cancel refused: the courier did not take the "
                "parcel back",
                order.id,
            )
            return Response(
                {
                    "detail": e.reason,
                    "error": {
                        "type": OrderCancelErrorType.PARCEL_WITH_COURIER,
                    },
                    "code": OrderCancelErrorType.PARCEL_WITH_COURIER,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except OrderCancellationError as e:
            # The service raises this for expected state-transition
            # failures (order already shipped, already canceled, stale
            # status, etc.). Surface it as a 400 so the frontend can
            # treat it as a conflict (refresh + toast) rather than the
            # generic "unexpected error" branch.
            logger.warning("Order %s cancel rejected: %s", order.id, e.reason)
            raise ValidationError(
                {"detail": str(e.reason)}, code="order_cancel_refused"
            ) from e
        except ValueError as e:
            logger.warning("Error canceling order: %s", e)
            raise ValidationError(
                {"detail": _("Unable to cancel this order.")},
                code="order_cancel_failed",
            ) from e

    @action(detail=False, methods=["GET"])
    def my_orders(self, request, *args, **kwargs):
        """List current user's orders."""
        if not request.user.is_authenticated:
            raise NotAuthenticated(
                _("Authentication is required to view your orders")
            )

        user_orders = OrderLifecycleService.get_user_orders(request.user.id)

        filtered_qs = self.filter_queryset(user_orders)

        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            filtered_qs,
            request,
            serializer_class=response_serializer_class,
        )

    @action(detail=True, methods=["POST"])
    def reorder(self, request, *args, **kwargs):
        """Clone a past order's items back into the user's active cart."""
        order = self.get_object()

        user = request.user
        if not user or not user.is_authenticated:
            raise NotAuthenticated(
                _("Authentication is required to reorder a past order.")
            )
        if order.user_id != user.id and not is_store_staff(user):
            raise PermissionDenied(
                _("You can only reorder your own past orders."),
                code="reorder_not_owner",
            )

        result = OrderReorder.reorder_to_cart(
            order=order,
            user=user,
            attribution=OrderAttributionService.input_from_request(
                request, None
            ),
        )
        response_serializer_class = self.get_response_serializer()
        serializer = response_serializer_class(data=result)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.validated_data)
