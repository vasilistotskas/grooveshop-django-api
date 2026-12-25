from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import (
    extend_schema_view,
)
from knox.models import get_token_model
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from cart.agent_token import mint_cart_token
from cart.checkout_reminder import (
    GuestConsent,
    end_reminders,
    note_checkout_visit,
    remind_guest,
)
from cart.filters.cart import CartFilter
from cart.models import Cart
from cart.serializers.cart import (
    CartSerializer,
    ReleaseReservationsRequestSerializer,
)
from cart.services import CartService
from cart.throttles import (
    CartAgentTokenThrottle,
    CartMutationAnonThrottle,
    CartMutationThrottle,
    CartQuoteAnonThrottle,
    CartQuoteThrottle,
    CheckoutReminderThrottle,
    CouponApplyThrottle,
)
from cart.views.cart_schema import serializers_config
from core.api.action_config import (
    create_schema_view_config,
)
from core.api.permissions import StoreStaffModelPermissions
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import AnonIpRateThrottle, UserBudgetThrottle
from core.api.views import BaseModelViewSet
from core.client_ip import edge_client_ip
from core.utils.i18n import resolve_request_language
from giftcard.throttles import gift_card_code_throttles
from order.checkout.offer import CheckoutOfferService
from order.checkout.pay_way_quote import PayWayQuote
from order.checkout.quote import OrderQuoteService
from order.checkout.quote_types import CheckoutQuote, ShippingChoice
from order.checkout.resume import quantities_of
from order.checkout.shipping_quote import ShippingQuote
from order.exceptions import (
    CartStockUnavailableError,
    InvalidGiftCardError,
    InvalidOrderDataError,
    LoyaltyRedemptionError,
    PayWayNotFoundError,
    PayWayUnavailableError,
    PickupPointUnfitError,
    ShippingRefusedError,
    StockReservationError,
)
from order.inventory.reservations import StockReservations
from order.models import StockReservation
from pay_way.models import PayWay
from promotion.coupon_picker import CouponPickerService
from promotion.coupons import CouponError, CouponService
from promotion.serializers import CartCouponSerializer
from tenant.membership import is_store_staff
from tenant.permissions import (
    IsCartEnabled,
    IsCatalogueEnabled,
    IsPromotionsEnabled,
)

logger = logging.getLogger(__name__)


@extend_schema_view(
    **create_schema_view_config(
        model_class=Cart,
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
        display_config={
            "tag": "Cart",
            "display_name": _("cart"),
            "display_name_plural": _("carts"),
        },
    )
)
class CartViewSet(BaseModelViewSet):
    cart_service: CartService
    queryset = Cart.objects.all()
    serializers_config = serializers_config
    filterset_class = CartFilter
    ordering_fields = [
        "id",
        "user",
        "created_at",
        "updated_at",
        "last_activity",
    ]
    ordering = ["-last_activity", "-created_at"]
    search_fields = ["user__email", "user__first_name", "user__last_name"]

    _MUTATION_ACTIONS = frozenset(
        {
            "update",
            "partial_update",
            "destroy",
            "reserve_stock",
            "release_reservations",
            "apply_coupon",
            "remove_coupon",
            "withdraw_checkout_reminder",
            "claim",
        }
    )

    # What an ``X-Cart-Token`` may do on the cart, spelled out: a
    # read, a quote, coupons, and (on the item routes) the lines.
    # Stock reservation and cart delete or edit are not here, so the
    # token is refused there.
    _CART_TOKEN_ACTIONS = frozenset(
        {
            "retrieve",
            "quote",
            "apply_coupon",
            "remove_coupon",
            "list_coupons",
        }
    )

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.cart_service = CartService(
            request=request,
            accepts_cart_token=self.action in self._CART_TOKEN_ACTIONS,
        )

    def get_permissions(self):
        if self.action == "list":
            # The staff listing of every cart: the store's staff keep it
            # whatever the shopper-facing cart does.
            self.permission_classes = [StoreStaffModelPermissions]
            return super().get_permissions()
        if self.action == "agent_token":
            self.permission_classes = [IsAuthenticated]
        elif self.action in {
            "apply_coupon",
            "remove_coupon",
            "list_coupons",
        }:
            # Guest-capable like the rest of the cart surface, but 404s
            # when the tenant's promotions plan flag is off.
            self.permission_classes = [IsPromotionsEnabled]
        else:
            # All other cart actions (retrieve, update, destroy, reserve_stock,
            # release_reservations, quote, claim, the checkout reminder)
            # support guest users via the X-Cart-Id header — anonymous requests must be permitted.
            self.permission_classes = [AllowAny]
        # Every shopper-facing cart action answers 404 while the store
        # does not take orders; the gates fire before the rest.
        self.permission_classes = [
            IsCatalogueEnabled,
            IsCartEnabled,
            *self.permission_classes,
        ]
        return super().get_permissions()

    def get_throttles(self):
        if self.action == "agent_token":
            return [
                CartAgentTokenThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        if self.action == "apply_coupon":
            # Coupon apply is a brute-forceable code oracle — cap it far
            # tighter than the generic cart-mutation burst limits.
            return [
                CouponApplyThrottle(),
                CartMutationThrottle(),
                CartMutationAnonThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        if self.action == "request_checkout_reminder":
            return [
                CheckoutReminderThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        if self.action == "quote":
            # A read with a budget of its own (``cart_quote``), so a
            # checkout that re-quotes on every change, or a platform
            # polling one, cannot use up the cart's write budget.
            return [
                # A quote prices gift cards, so it carries their
                # guessing budget.
                *gift_card_code_throttles(
                    self.request, self.get_request_serializer()
                ),
                CartQuoteThrottle(),
                CartQuoteAnonThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        if self.action in self._MUTATION_ACTIONS:
            # Per-minute burst limits layered ON TOP of the global daily caps
            # (DEFAULT_THROTTLE_CLASSES) — include the defaults explicitly so
            # the override supplements rather than replaces them.
            return [
                CartMutationThrottle(),
                CartMutationAnonThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        return super().get_throttles()

    def get_queryset(self):
        """
        Return optimized queryset based on user permissions.

        Uses Cart.objects.for_detail() for optimized queries.
        """
        user = self.request.user

        if is_store_staff(user):
            return Cart.objects.for_list()
        elif user.is_authenticated:
            return Cart.objects.for_detail().filter(user=user)
        elif self.cart_service.cart:
            return Cart.objects.for_detail().filter(
                id=self.cart_service.cart.id
            )

        return Cart.objects.none()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["cart"] = self.cart_service.cart
        return context

    def create(self, request, *args, **kwargs):
        return Response(
            {"detail": _("Method not allowed."), "code": "method_not_allowed"},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def retrieve(self, request, *args, **kwargs):
        # The service resolved the cart in ``initial()`` (and merged a
        # guest cart into it); only a visitor with no cart yet needs one
        # created here.
        cart = self.cart_service.cart or self.cart_service.get_or_create_cart()
        if not cart:
            return self._cart_not_found()
        # Re-load through for_detail() so the items are prefetched and the
        # totals are annotated: the cart_service returns a bare row whose
        # total_* properties would otherwise re-run get_items() several
        # times and the nested items serializer would N+1 per line (G0081).
        cart = CartService.load_for_detail(cart)
        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(cart)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    def update(self, request, *args, **kwargs):
        cart = self.cart_service.get_or_create_cart()
        if not cart:
            return self._cart_not_found()
        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(
            cart, data=request.data, partial=kwargs.pop("partial", False)
        )
        request_serializer.is_valid(raise_exception=True)
        self.perform_update(request_serializer)

        # Re-load optimized so the response serialization reads prefetched
        # items + annotated totals rather than re-querying per property/line
        # (G0081).
        cart = CartService.load_for_detail(cart)
        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            cart, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        if self.cart_service.cart is not None:
            with transaction.atomic():
                cart = self.cart_service.lock_cart()
                if cart is None:
                    return self._cart_not_found()
                cart.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _cart_not_found() -> Response:
        return Response(
            {"detail": _("Cart not found"), "code": "cart_not_found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    def _cart_detail_response(self, cart, status_code=status.HTTP_200_OK):
        """Serialize the cart the same way ``retrieve`` does (optimized
        reload so items are prefetched and totals annotated)."""
        cart = CartService.load_for_detail(cart)
        response_serializer = CartSerializer(
            cart, context=self.get_serializer_context()
        )
        return Response(response_serializer.data, status=status_code)

    @action(detail=False, methods=["post"], url_path="coupon")
    def apply_coupon(self, request, *args, **kwargs):
        """Attach a coupon code to the cart and return the updated cart."""
        cart = self.cart_service.get_or_create_cart()
        if not cart:
            return Response(
                {"detail": _("Cart not found"), "code": "cart_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        request_serializer_class = self.get_request_serializer()
        request_serializer = request_serializer_class(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        try:
            CouponService.apply(
                cart,
                request_serializer.validated_data["code"],
                user=self.cart_service.owner,
            )
        except CouponError as exc:
            return Response(
                {
                    "detail": exc.message,
                    "reason": exc.reason,
                    "code": exc.reason,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._cart_detail_response(cart)

    @action(detail=False, methods=["delete"], url_path="coupon")
    def remove_coupon(self, request, *args, **kwargs):
        """Detach the applied coupon code from the cart."""
        cart = self.cart_service.get_or_create_cart()
        if not cart:
            return Response(
                {"detail": _("Cart not found"), "code": "cart_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        CouponService.remove(cart)
        return self._cart_detail_response(cart)

    @action(
        detail=False,
        methods=["get"],
        url_path="coupons",
        # A bare array, not a page: ``pagination_class=None`` is the
        # project's convention for saying so to the schema generator
        # (src/core/api/schema.py), and ``filter_backends=[]`` stops the
        # cart's admin FilterSet documenting query params this action
        # never reads.
        pagination_class=None,
        filter_backends=[],
    )
    def list_coupons(self, request, *args, **kwargs):
        """List the coupons this cart may use, each with its verdict.

        A read, so it neither creates a cart nor 404s without one: a
        shopper with no cart yet simply has no coupons to judge.
        """
        cart = self.cart_service.get_existing_cart()
        owner = self.cart_service.owner
        options = (
            CouponPickerService.available(
                cart,
                user=owner,
                email=getattr(owner, "email", "") or "",
            )
            if cart
            else []
        )
        serializer = CartCouponSerializer(options, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _guest_cart(self) -> Cart | Response:
        """The guest cart the request names, or the refusal: an account is
        reminded by its own purchases and subscriptions, never by a tick
        that would name another address."""
        if self.request.user.is_authenticated:
            return Response(
                {
                    "detail": _("Only a guest's cart can be reminded of."),
                    "code": "guest_cart_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self.cart_service.get_existing_cart() or self._cart_not_found()

    @action(detail=False, methods=["post"], url_path="checkout-reminder")
    def request_checkout_reminder(self, request, *args, **kwargs):
        """The guest at the checkout ticked the marketing box."""
        cart = self._guest_cart()
        if isinstance(cart, Response):
            return cart
        request_serializer = self.get_request_serializer()(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        data = request_serializer.validated_data
        if not remind_guest(
            cart,
            GuestConsent(
                email=data["email"],
                text=data["consent_text"],
                language=resolve_request_language(request),
                ip=edge_client_ip(request),
                user_agent=request.headers.get("User-Agent", ""),
            ),
        ):
            return self._cart_not_found()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["delete"], url_path="checkout-reminder")
    def withdraw_checkout_reminder(self, request, *args, **kwargs):
        """The guest unticked it."""
        cart = self._guest_cart()
        if isinstance(cart, Response):
            return cart
        end_reminders(cart)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"])
    def claim(self, request, *args, **kwargs):
        """The shopper opened a link that names a guest cart."""
        request_serializer = self.get_request_serializer()(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        claimed = self.cart_service.claim(
            request_serializer.validated_data["uuid"]
        )
        if claimed is None:
            return self._cart_not_found()
        cart, merged = claimed
        response_serializer = self.get_response_serializer()(
            {"cart": CartService.load_for_detail(cart), "merged": merged},
            context=self.get_serializer_context(),
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["post"], url_path="agent-token")
    def agent_token(self, request, *args, **kwargs):
        """Mint a cart token for the signed-in shopper's own cart.

        Knox logins only: a token is bound to the login that minted it
        and dies with it. The cart is created when the shopper has none,
        as every other cart endpoint does.
        """
        if not isinstance(request.auth, get_token_model()):
            return Response(
                {
                    "detail": _("A signed-in session is required."),
                    "code": "session_required",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        cart = self.cart_service.get_or_create_cart()
        token = mint_cart_token(cart, request.auth)
        return Response(
            {
                "token": token,
                "expires_in": settings.CART_AGENT_TOKEN_TTL_SECONDS,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="reserve-stock")
    def reserve_stock(self, request, *args, **kwargs):
        """
        Reserve stock for all cart items during checkout.

        This endpoint is called when the customer begins the checkout process.
        It creates temporary stock reservations (the store's
        STOCK_RESERVATION_TTL_MINUTES) for all items
        in the cart to prevent other customers from purchasing the same items
        while this customer completes payment.

        The reservation IDs returned should be stored by the frontend and used
        during order creation to convert reservations to permanent stock decrements.
        """
        # Get the cart for the current user or guest
        cart = self.cart_service.get_or_create_cart()
        if not cart:
            return Response(
                {"detail": "Cart not found", "code": "cart_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Get cart items with product information
        cart_items = cart.get_items()

        if not cart_items:
            return Response(
                {
                    "detail": "Cart is empty. Cannot reserve stock for empty cart.",
                    "code": "cart_empty",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The cart's holds are replaced as a whole: its own earlier holds
        # never count against it, and a product it no longer wants is freed.
        try:
            reservations = StockReservations.reserve_cart_stock(
                cart, quantities_of(cart_items)
            )
        except Cart.DoesNotExist:
            return Response(
                {"detail": "Cart not found", "code": "cart_not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except CartStockUnavailableError as exc:
            # Log it, or the resulting 409 is unanswerable from server logs.
            names = {
                item.product_id: item.product.safe_translation_getter(
                    "name", any_language=True
                )
                for item in cart_items
            }
            failed_items = []
            for shortfall in exc.shortfalls:
                logger.info(
                    "Stock reservation rejected: cart=%s product=%s "
                    "available=%s requested=%s",
                    cart.uuid,
                    shortfall.product_id,
                    shortfall.available,
                    shortfall.requested,
                )
                failed_items.append(
                    {
                        "product_id": shortfall.product_id,
                        "product_name": names.get(shortfall.product_id),
                        "available": shortfall.available,
                        "requested": shortfall.requested,
                    }
                )
            return Response(
                {
                    "detail": "Insufficient stock for one or more items",
                    "failed_items": failed_items,
                    "code": "insufficient_stock",
                },
                status=status.HTTP_409_CONFLICT,
            )
        reservation_ids = [reservation.id for reservation in reservations]

        # Return success with reservation IDs
        return Response(
            {
                "reservation_ids": reservation_ids,
                "message": f"Successfully reserved stock for {len(reservation_ids)} items",
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="release-reservations")
    def release_reservations(self, request, *args, **kwargs):
        """
        Release stock reservations.

        This endpoint is called when:
        - Customer abandons checkout
        - Payment fails
        - Customer navigates away from checkout

        It releases the temporary stock reservations, making the stock
        available for other customers to purchase.
        """
        # Validate through the serializer this action already DECLARES
        # in `serializers_config` and never instantiated. The raw list
        # went straight into `id__in`, so `{"reservationIds": ["abc"]}`
        # from an anonymous caller raised `ValueError` deep inside
        # queryset evaluation — an unhandled 500 with a traceback, on an
        # endpoint any visitor can reach. It also bounded nothing, so one
        # request could put an arbitrarily long `IN (...)` list on the
        # database.
        request_serializer = ReleaseReservationsRequestSerializer(
            data=request.data
        )
        if not request_serializer.is_valid():
            # `{"detail": ...}` rather than DRF's field-keyed default,
            # because that is the shape every other error on this action
            # already returns and the shape the storefront reads. The
            # message is the serializer's own, not a fixed string: a
            # list of 101 valid integers is not "a list of integers"
            # problem, and telling the caller it is sends them looking
            # in the wrong place.
            errors = request_serializer.errors.get("reservation_ids") or []
            detail = (
                str(errors[0])
                if errors
                else "reservation_ids must be a list of integers"
            )
            return Response(
                {"detail": detail, "code": "invalid_reservation_ids"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        reservation_ids = request_serializer.validated_data["reservation_ids"]

        if not reservation_ids:
            return Response(
                {
                    "detail": "reservation_ids is required",
                    "code": "reservation_ids_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Ownership gate: a reservation
        # belongs to the requester if it was made by their user account
        # OR its session_id matches the current cart's UUID. The ids come
        # straight from the request body, so without this any caller could
        # enumerate integer ids and free other customers' holds (IDOR).
        cart = self.cart_service.cart
        cart_uuid = str(cart.uuid) if cart else ""
        ownership = Q(pk__in=[])  # default: nothing
        if request.user.is_authenticated:
            ownership |= Q(reserved_by=request.user)
        if cart_uuid:
            ownership |= Q(session_id=cart_uuid)

        # ``consumed`` comes along because it decides the outcome below,
        # not just ownership.
        owned_state = dict(
            StockReservation.objects.filter(
                ownership, id__in=reservation_ids
            ).values_list("id", "consumed")
        )

        released_count = 0
        already_inactive_count = 0
        failed_releases = []

        for reservation_id in reservation_ids:
            try:
                key = int(reservation_id)
            except TypeError, ValueError:
                key = None

            if key is None or key not in owned_state:
                failed_releases.append(
                    {
                        "reservation_id": reservation_id,
                        "error": "Reservation not found for this cart",
                    }
                )
                continue

            if owned_state[key]:
                # Already consumed, which is the state this endpoint
                # exists to reach — so it is a no-op, not a failure.
                #
                # Placing an order CONSUMES its reservations, and the
                # checkout then releases the ids it was holding. That
                # raced on every offline order: the backend answered 200
                # carrying ``failed_releases``, the storefront read that
                # as a failure and showed an error toast on top of the
                # success one, and the shopper never reached the success
                # page (order #274, 2026-09-10). Reporting "the stock is
                # not held" as an error was the bug; the release itself
                # had nothing left to do.
                already_inactive_count += 1
                released_count += 1
                logger.info(
                    "Stock reservation %s was already inactive "
                    "(consumed by an order or a previous release) — "
                    "nothing to release",
                    key,
                )
                continue

            try:
                StockReservations.release_reservation(reservation_id)
                released_count += 1
            except StockReservationError as exc:
                # The reason goes in the MESSAGE, not just ``exc_info``:
                # the production formatter builds its JSON from a format
                # string, so a traceback is appended as separate,
                # unparseable lines after the object and is lost to log
                # shipping. "Failed to release stock reservation 282"
                # with no reason is what made #274 take a log dive to
                # explain.
                logger.warning(
                    "Failed to release stock reservation %s: %s",
                    reservation_id,
                    exc,
                    exc_info=True,
                )
                failed_releases.append(
                    {
                        "reservation_id": reservation_id,
                        # Never the exception text — CodeQL
                        # py/stack-trace-exposure.
                        "error": _(
                            "Release failed — the reservation may already "
                            "be released or expired."
                        ),
                    }
                )

        # Return success even if some releases failed
        # (they may have already been released or expired)
        response_data: dict[str, str | int | list] = {
            "message": f"Released {released_count} of {len(reservation_ids)} reservations",
            "released_count": released_count,
        }

        if failed_releases:
            response_data["failed_releases"] = failed_releases

        return Response(response_data, status=status.HTTP_200_OK)

    def _offered_pay_way(
        self, pay_way_id: int, shipping: ShippingChoice | None
    ) -> PayWay | Response:
        """The pay way a checkout call names, or the response refusing it.

        Accepted exactly when the quote would list it
        (``PayWayQuote.offered_pay_way``); order creation refuses
        the rest by the same call and words it its own way
        (``OrderViewSet._validate_and_create``).
        """
        try:
            return PayWayQuote.offered_pay_way(pay_way_id, shipping)
        except PayWayNotFoundError:
            return Response(
                {
                    "detail": f"Payment method with ID {pay_way_id} not found",
                    "code": "pay_way_not_found",
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        except PayWayUnavailableError:
            return Response(
                {
                    "detail": _(
                        "The selected payment method is not available "
                        "for this order."
                    ),
                    "reason": "pay_way_unavailable",
                    "code": "pay_way_unavailable",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    def _quote(
        self,
        cart: Cart,
        data: dict,
        *,
        pay_way: PayWay | None,
        shipping: ShippingChoice | None,
    ) -> CheckoutQuote | Response:
        """The checkout quote for a request body (``data``, validated),
        or the 400 that refuses it.

        ``OrderQuoteService.quote`` is what order creation runs too, so
        the quote is the total the order is created at.

        Points are priced only for the signed-in customer who owns the
        cart. A cart token names the owner without being the owner: its
        holder may not price the owner's points, whose refusal says the
        balance. So a token request with points is refused like a
        guest's, before anything is priced.

        A delivery that cannot be priced, or a pickup point that does not
        fit, is answered with its own code (``ShippingRefusal``,
        ``PickupPointUnfitError``) instead of ``invalid_order_data``: a
        client branches on it to drop the selection.
        """
        loyalty_points = data.get("loyalty_points_to_redeem")
        user = self.cart_service.owner
        if loyalty_points and (
            user is None or self.cart_service.token_cart is not None
        ):
            return Response(
                {
                    "detail": _(
                        "Loyalty redemption requires a signed-in customer."
                    ),
                    "reason": "loyalty_requires_authentication",
                    "code": "loyalty_requires_authentication",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            return OrderQuoteService.quote(
                cart,
                user=user,
                email=data.get("email") or "",
                pay_way=pay_way,
                shipping=shipping,
                loyalty_points=loyalty_points,
                gift_card_codes=data.get("gift_card_codes"),
            )
        except LoyaltyRedemptionError as exc:
            return Response(
                {
                    "detail": exc.reason,
                    "reason": exc.code,
                    "code": exc.code,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ShippingRefusedError as exc:
            return Response(
                {
                    "detail": exc.message,
                    "reason": exc.reason,
                    "code": exc.reason,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except PickupPointUnfitError as exc:
            # Before InvalidOrderDataError, which it subclasses: the client
            # drops the locker and picks another one.
            return Response(
                {
                    "detail": exc.message,
                    "reason": exc.code,
                    "code": exc.code,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except InvalidOrderDataError as exc:
            return self._invalid_order_data(exc)
        except InvalidGiftCardError as exc:
            return Response(
                {
                    "detail": exc.message,
                    "reason": exc.reason,
                    "code": exc.reason,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    @staticmethod
    def _invalid_order_data(exc: InvalidOrderDataError) -> Response:
        """Order creation's refusal shape: a fixed detail and the
        field-scoped messages, never the exception's own text."""
        logger.warning("Invalid order data: %s", exc)
        return Response(
            {
                "detail": _("Invalid order data"),
                "field_errors": exc.field_errors,
                "code": "invalid_order_data",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    @action(detail=False, methods=["post"], url_path="quote")
    def quote(self, request, *args, **kwargs):
        """What checkout charges for the cart with the choices made so far.

        The cart is found as order creation finds it
        (``get_existing_cart``): a quote never creates one. Stock, the
        cart's validity, the wholesale minimum and the legal texts are
        order creation's to judge; a quote only prices.
        """
        cart = self.cart_service.get_existing_cart()
        if not cart:
            return self._cart_not_found()
        if not cart.items.exists():
            return Response(
                {
                    "detail": _(
                        "Cart is empty. Please add items before checkout."
                    ),
                    "code": "cart_empty",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Only the checkout page asks for a shopper's quote. The shopping
        # assistant asks for an account's with a cart token: a question
        # about the total, not a visit to the checkout.
        if self.cart_service.token_cart is None:
            note_checkout_visit(cart)

        request_serializer = self.get_request_serializer()(data=request.data)
        request_serializer.is_valid(raise_exception=True)
        data = request_serializer.validated_data
        country_id = data.get("country_id") or None
        region_id = data.get("region_id") or None

        # A delivery is priced once it is chosen: a kind and a country.
        shipping = None
        if data.get("shipping_kind") and country_id:
            shipping = ShippingChoice.of(data)
        pay_way = None
        if data.get("pay_way_id"):
            pay_way = self._offered_pay_way(data["pay_way_id"], shipping)
            if isinstance(pay_way, Response):
                return pay_way

        quote = self._quote(
            cart,
            data,
            pay_way=pay_way,
            shipping=shipping,
        )
        if isinstance(quote, Response):
            return quote

        response_serializer = self.get_response_serializer()(
            quote,
            context={
                "shipping_options": (
                    ShippingQuote.shipping_options(
                        quote, country_id=country_id, region_id=region_id
                    )
                    if country_id
                    else None
                ),
                "pay_ways": PayWayQuote.pay_way_options(quote, shipping),
                "checkout_offer": CheckoutOfferService.for_quote(
                    cart,
                    quote,
                    user=self.cart_service.owner,
                    email=data.get("email") or "",
                ),
            },
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)
