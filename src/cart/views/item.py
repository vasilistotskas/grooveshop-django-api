from __future__ import annotations

from django.db import transaction
from django.http import Http404
from django.utils.translation import gettext_lazy as _
from drf_spectacular.openapi import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema_view,
)
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from cart.agent_token import CART_TOKEN_PARAMETER
from cart.filters.item import CartItemFilter
from cart.lines import CartLines, WantedLine
from cart.models import CartItem
from cart.serializers.cart import (
    CartItemMutationResponseSerializer,
    CartLineLimitErrorSerializer,
    CartSerializer,
)
from cart.serializers.item import (
    CartItemCreateSerializer,
    CartItemSerializer,
    CartItemUpdateSerializer,
    CartListSerializer,
    first_touch,
)
from cart.services import CartService
from cart.throttles import CartMutationAnonThrottle, CartMutationThrottle
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
)
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import AnonIpRateThrottle, UserBudgetThrottle
from core.api.views import BaseModelViewSet
from meta_capi.browse import report_browse_event
from meta_capi.events import StandardEvent
from tenant.membership import is_store_staff
from tenant.permissions import IsCartEnabled, IsCatalogueEnabled

GUEST_CART_HEADERS = [
    OpenApiParameter(
        name="X-Cart-Id",
        type=OpenApiTypes.UUID,
        location=OpenApiParameter.HEADER,
        description="Guest cart UUID. Used to identify and maintain guest cart sessions.",
        required=False,
    ),
]

CART_TOKEN_HEADERS = [*GUEST_CART_HEADERS, CART_TOKEN_PARAMETER]

serializers_config: SerializersConfig = {
    "list": ActionConfig(
        response=CartItemSerializer,
        many=True,
        operation_id="listCartItem",
        summary=_("List cart items"),
        description=_(
            "Retrieve a list of cart items with filtering and search capabilities. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "create": ActionConfig(
        request=CartItemCreateSerializer,
        response=CartItemMutationResponseSerializer,
        # The cart is full (``cart_line_limit``), beside what any 400 is.
        responses={400: CartLineLimitErrorSerializer},
        operation_id="createCartItem",
        summary=_("Create a cart item"),
        description=_(
            "Add a product to the cart, or more units of one it holds. For "
            "guest users, include X-Cart-Id header to maintain cart session. "
            "A cart takes a limited number of different products: a new one "
            "beyond it is refused with 400 (``cart_line_limit``, ``limit`` "
            "says how many). More units of a product already there are not."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "replace": ActionConfig(
        request=CartListSerializer,
        response=CartSerializer,
        # The list is longer than a cart may be (``cart_line_limit``), beside
        # what any 400 is.
        responses={400: CartLineLimitErrorSerializer},
        operation_id="replaceCartItems",
        summary=_("Set the whole list of the cart"),
        description=_(
            "Make the list the cart's products, or change nothing. A product "
            "the cart holds that is not in the list is removed, one in both "
            "keeps its line (its id and the price it was added at) and gets "
            "the list's quantity, and an empty list empties the cart. Answers "
            "the cart, as ``GET /cart`` does. When any line is refused, "
            "no line is written and the 400 names every refused line: "
            "``fields.items`` holds, under the line's place in the list "
            "(from ``0``), its ``product`` or its ``quantity`` with the code "
            "an add or a change of quantity has: ``product_unavailable``, "
            "``does_not_exist``, ``insufficient_stock``, "
            "``quantity_not_positive``, ``quantity_too_large``; and "
            "``duplicate_product`` for a product that is in the list already. "
            "A list longer than a cart may be is refused with "
            "``cart_line_limit`` (``limit`` says how many). It counts as one "
            "change of the cart. For guest users, include X-Cart-Id header to "
            "maintain cart session."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "retrieve": ActionConfig(
        response=CartItemSerializer,
        operation_id="retrieveCartItem",
        summary=_("Retrieve a cart item"),
        description=_(
            "Get detailed information about a specific cart item. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "update": ActionConfig(
        request=CartItemUpdateSerializer,
        response=CartItemMutationResponseSerializer,
        operation_id="updateCartItem",
        summary=_("Update a cart item"),
        description=_(
            "Update cart item information. Requires authentication. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "partial_update": ActionConfig(
        request=CartItemUpdateSerializer,
        response=CartItemMutationResponseSerializer,
        operation_id="partialUpdateCartItem",
        summary=_("Partially update a cart item"),
        description=_(
            "Partially update cart item information. Requires authentication. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "destroy": ActionConfig(
        operation_id="destroyCartItem",
        summary=_("Delete a cart item"),
        description=_(
            "Delete a cart item. Requires authentication. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart Items"],
        parameters=CART_TOKEN_HEADERS,
    ),
}


@extend_schema_view(
    **create_schema_view_config(
        model_class=CartItem,
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
        display_config={
            "tag": "Cart Items",
            "display_name": _("cart item"),
            "display_name_plural": _("cart items"),
        },
    )
)
class CartItemViewSet(BaseModelViewSet):
    staff_actions = frozenset({"list"})
    queryset = CartItem.objects.all()
    serializers_config = serializers_config
    filterset_class = CartItemFilter
    ordering_fields = [
        "id",
        "created_at",
        "updated_at",
        "quantity",
        "cart__id",
        "cart__last_activity",
        "product__id",
    ]
    ordering = ["-cart__last_activity", "-created_at"]
    search_fields = [
        "product__translations__name",
        "cart__user__email",
    ]
    cart_service: CartService

    _MUTATION_ACTIONS = frozenset(
        {"create", "replace", "update", "partial_update", "destroy"}
    )

    def get_permissions(self):
        # All cart item operations support guest users via X-Cart-Id header.
        # get_queryset() enforces ownership so non-admin users only see their
        # own cart's items.
        self.permission_classes = [
            IsCatalogueEnabled,
            IsCartEnabled,
            AllowAny,
        ]
        return super().get_permissions()

    def get_throttles(self):
        if self.action in self._MUTATION_ACTIONS:
            # Layer per-minute burst limits ON TOP of the global daily caps.
            return [
                CartMutationThrottle(),
                CartMutationAnonThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        return super().get_throttles()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.cart_service = CartService(
            request=request, accepts_cart_token=True
        )

    def get_queryset(self):
        user = self.request.user

        # Route through the optimizers so the nested ProductSerializer in the
        # item list doesn't N+1 per line (G0088): for_list() prefetches the
        # product + translations, for_detail() adds product images.
        base = (
            CartItem.objects.for_list()
            if self.action == "list"
            else CartItem.objects.for_detail()
        )

        if is_store_staff(user):
            return base

        if not self.cart_service.cart:
            return CartItem.objects.none()

        return base.filter(cart=self.cart_service.cart)

    def _repoint_to_bound_cart(self, item):
        """Point an item's ``cart`` at the service's BOUND instance.

        The optimizers' ``select_related("cart")`` and get_object's
        lazy load materialize fresh cart objects, which silently price
        the line at retail for wholesale buyers. Only items of the
        request's own cart are re-pointed — staff listings of other
        carts stay untouched. (The base viewset instantiates response
        serializers directly, so this can't hook get_serializer.)
        """
        bound_cart = self.cart_service.cart
        if (
            bound_cart is not None
            and getattr(bound_cart, "_b2b_pricing", None) is not None
            and item.cart_id == bound_cart.pk
        ):
            item.cart = bound_cart
        return item

    def get_object(self):
        pk = self.kwargs.get("pk")

        try:
            obj = CartItem.objects.get(pk=pk)

            if obj.cart != self.cart_service.cart:
                self.permission_denied(
                    self.request,
                    message=str(
                        _(
                            "You do not have permission to access this cart item."
                        )
                    ),
                )

            return self._repoint_to_bound_cart(obj)
        except CartItem.DoesNotExist:
            raise Http404(str(_("No CartItem matches the given query.")))

    def _lock_cart(self) -> None:
        if self.cart_service.lock_cart() is None:
            raise NotFound(_("Cart not found"), code="cart_not_found")

    def get_object_for_update(self):
        # The cart's row before the line's, as every writer of its lines.
        # A request without a cart addresses no line: get_object refuses it.
        if self.cart_service.cart is not None:
            self._lock_cart()
        return super().get_object_for_update()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["cart"] = self.cart_service.cart
        context["cart_service"] = self.cart_service
        return context

    def list(self, request, *args, **kwargs):
        bound_cart = self.cart_service.cart
        if (
            bound_cart is not None
            and getattr(bound_cart, "_b2b_pricing", None) is not None
        ):
            items = [
                self._repoint_to_bound_cart(item)
                for item in self.filter_queryset(self.get_queryset())
            ]
            return self.paginate_and_serialize(
                items, request, serializer_class=self.get_response_serializer()
            )
        return super().list(request, *args, **kwargs)

    def _reload_line(self, item):
        """The written line through ``for_detail()``: the bare row the
        write returns would N+1 on its product's translations, images,
        counts and attributes when serialized."""
        return self._repoint_to_bound_cart(
            CartItem.objects.for_detail().get(pk=item.pk)
        )

    def _report_add_to_cart(self, item, quantity: int) -> None:
        report_browse_event(
            self.request,
            StandardEvent.ADD_TO_CART,
            product_id=item.product_id,
            quantity=quantity,
        )

    def perform_create(self, serializer):
        super().perform_create(serializer)
        # The units this request added, not the line's new total.
        self._report_add_to_cart(
            serializer.instance, serializer.validated_data["quantity"]
        )
        serializer.instance = self._reload_line(serializer.instance)

    def perform_update(self, serializer):
        before = serializer.instance.quantity
        super().perform_update(serializer)
        added = serializer.instance.quantity - before
        if added > 0:
            self._report_add_to_cart(serializer.instance, added)
        serializer.instance = self._reload_line(serializer.instance)

    def _start_cart(self) -> None:
        """Give a visitor who has no cart yet the one this request fills."""
        if not self.cart_service.cart:
            self.cart_service.cart = self.cart_service.get_or_create_cart()
            self.cart_service.cart_items = (
                self.cart_service.cart.get_items()
                if self.cart_service.cart
                else []
            )

    def create(self, request, *args, **kwargs):
        self._start_cart()

        # Before the stock check reads the line this adds to.
        with transaction.atomic():
            self._lock_cart()
            return super().create(request, *args, **kwargs)

    @action(detail=False, methods=["put"])
    def replace(self, request, *args, **kwargs):
        """Set the whole list of the cart, or change nothing."""
        if (
            self.cart_service.cart is None
            and self.cart_service.owner is None
            and self.cart_service.cart_id is not None
        ):
            raise NotFound(_("Cart not found"), code="cart_not_found")
        request_serializer = self.get_request_serializer()(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        data = request_serializer.validated_data
        # A refusal leaves no new cart behind either.
        with transaction.atomic():
            self._start_cart()
            self._lock_cart()
            cart = self.cart_service.cart
            assert cart is not None
            CartLines(cart).replace(
                [
                    WantedLine(line["product"], line["quantity"])
                    for line in data["items"]
                ],
                touch=first_touch(request, data),
            )
        # Drawn after the commit: the cart's checkout, its payment's
        # settlement and a merge wait for the cart's row, not for this too.
        # One of the last two can take the cart first, and the written list is
        # answered 404 (``CartService.load_for_detail``).
        response_serializer = self.get_response_serializer()(
            CartService.load_for_detail(cart),
            context=self.get_serializer_context(),
        )
        return Response(response_serializer.data)

    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def perform_destroy(self, instance):
        if not CartLines.remove(CartItem.objects.filter(pk=instance.pk)):
            raise Http404(str(_("No CartItem matches the given query.")))

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            self.perform_destroy(instance)
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Http404:
            return Response(
                {
                    "detail": _(
                        "You do not have permission to delete this cart item."
                    ),
                    "code": "cart_item_forbidden",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
