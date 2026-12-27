from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.openapi import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
)

from cart.agent_token import CART_TOKEN_PARAMETER
from cart.serializers.cart import (
    CartAgentTokenResponseSerializer,
    CartClaimRequestSerializer,
    CartClaimSerializer,
    CartQuoteRequestSerializer,
    CartSerializer,
    CartWriteSerializer,
    CheckoutReminderRequestSerializer,
    CouponApplyRequestSerializer,
    CouponErrorResponseSerializer,
    ReleaseReservationsRequestSerializer,
    ReleaseReservationsResponseSerializer,
    ReserveStockResponseSerializer,
)
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
)
from core.api.serializers import ErrorResponseSerializer
from order.serializers.quote import CartQuoteSerializer
from promotion.serializers import CartCouponSerializer

GUEST_CART_HEADERS = [
    OpenApiParameter(
        name="X-Cart-Id",
        type=OpenApiTypes.UUID,
        location=OpenApiParameter.HEADER,
        description=(
            "Cart UUID for guest users. Used to identify and maintain "
            "guest cart sessions. Sequential integer IDs were enumerable "
            "metadata, so the public identifier is the UUID inherited "
            "from ``UUIDModel``."
        ),
        required=False,
    ),
]

CART_TOKEN_HEADERS = [*GUEST_CART_HEADERS, CART_TOKEN_PARAMETER]

serializers_config: SerializersConfig = {
    "list": ActionConfig(
        response=CartSerializer,
        many=True,
        operation_id="listCart",
        summary=_("Get cart"),
        description=_(
            "Get a cart. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "retrieve": ActionConfig(
        response=CartSerializer,
        operation_id="retrieveCart",
        summary=_("Get cart"),
        description=_(
            "Get a cart. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "update": ActionConfig(
        request=CartWriteSerializer,
        response=CartSerializer,
        operation_id="updateCart",
        summary=_("Update cart"),
        description=_(
            "Update a cart. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "partial_update": ActionConfig(
        request=CartWriteSerializer,
        response=CartSerializer,
        operation_id="partialUpdateCart",
        summary=_("Update cart"),
        description=_(
            "Update a cart. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "destroy": ActionConfig(
        operation_id="destroyCart",
        summary=_("Delete cart"),
        description=_(
            "Delete a cart. For guest users, include X-Cart-Id header to maintain cart session."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "create": ActionConfig(
        operation_id="createCart",
        summary=_("Create cart"),
        description=_("Cart creation is not allowed via API."),
        tags=["Cart"],
        responses={405: ErrorResponseSerializer},
    ),
    "reserve_stock": ActionConfig(
        response=ReserveStockResponseSerializer,
        operation_id="reserveCartStock",
        summary=_("Reserve stock for cart items"),
        description=_(
            "Reserve stock for all items in the cart during checkout. "
            "Creates temporary stock reservations that last the store's "
            "reservation time. "
            "Returns list of reservation IDs to be used during order creation."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "release_reservations": ActionConfig(
        request=ReleaseReservationsRequestSerializer,
        response=ReleaseReservationsResponseSerializer,
        operation_id="releaseCartReservations",
        summary=_("Release stock reservations"),
        description=_(
            "Release stock reservations when checkout is abandoned or payment fails. "
            "This makes the reserved stock available for other customers."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "quote": ActionConfig(
        request=CartQuoteRequestSerializer,
        response=CartQuoteSerializer,
        operation_id="quoteCart",
        summary=_("Quote the cart's checkout total"),
        description=_(
            "What checkout charges for the cart with the choices made so "
            "far, computed by the function order creation uses: the "
            "products, the promotions, the delivery, the pay-way fee, the "
            "loyalty discount and the gift cards, and the amount due. A "
            "row that depends on a choice the request did not make is "
            "null. Also lists every delivery and pay way on "
            "offer at the price this cart would be charged. Send "
            "``expectedTotal`` back when creating the order: it is then "
            "created only at this total. A quote asked with "
            "``X-Cart-Token`` is the cart owner's price."
        ),
        tags=["Cart"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "apply_coupon": ActionConfig(
        request=CouponApplyRequestSerializer,
        response=CartSerializer,
        responses={400: CouponErrorResponseSerializer},
        operation_id="applyCartCoupon",
        summary=_("Apply a coupon code to the cart"),
        description=_(
            "Attach a coupon code to the cart. Returns the updated cart "
            "with promotion discount fields. Rejections carry a "
            "machine-readable reason."
        ),
        tags=["Cart"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "request_checkout_reminder": ActionConfig(
        request=CheckoutReminderRequestSerializer,
        responses={204: None},
        operation_id="requestCheckoutReminder",
        summary=_("Remind a guest of the checkout they leave"),
        description=_(
            "The guest at the checkout ticked the marketing box: keep the "
            "email address and the consent, and send the store's checkout "
            "reminders to it if no order follows. Send it when the box is "
            "ticked with a valid address, and again when the address "
            "changes. ``consentText`` is the sentence the guest was shown, "
            "composed by the storefront's server, never sent by the browser. "
            "The address is deleted with the order, after the last "
            "reminder, or when the reminders' time is over. Answers 204 "
            "whatever the address, also when it is not kept because its "
            "owner opted out, it was reminded in the last 30 days, or the "
            "store sends no reminders. A signed-in shopper is refused "
            "(``guest_cart_required``)."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "withdraw_checkout_reminder": ActionConfig(
        responses={204: None},
        operation_id="withdrawCheckoutReminder",
        summary=_("Take back a guest's consent to checkout reminders"),
        description=_(
            "The guest unticked the marketing box: the address and the "
            "consent are deleted. Answers 204 also when there was none."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "claim": ActionConfig(
        request=CartClaimRequestSerializer,
        response=CartClaimSerializer,
        operation_id="claimCart",
        summary=_("Take over the guest cart a link names"),
        description=_(
            "For a link that opens a guest's cart: the checkout reminder's, "
            "or the one the shopping assistant hands out. Send the link's "
            "cart in the body and the shopper's own, when they have one, in "
            "X-Cart-Id as always. A shopper who has products keeps their own "
            "cart: the link's products are added to it, as at sign-in, and "
            "the link's cart is gone. A product both carts hold adds up, while "
            "it is in stock to at most the stock and the units of the "
            "shopper's unpaid orders from that cart; one only the link's cart "
            "holds moves as it is while the shopper's cart has room for "
            "another product, and is left out otherwise (``mergeWarning`` of "
            "the cart says so). The link's coupon comes along when the "
            "shopper's cart has none that can be used, and only if this one "
            "can. A guest with none goes on with the link's cart. A link whose "
            "cart is gone (ordered, or already added) adds nothing and answers "
            "the shopper's own cart while it holds products, else 404 "
            "(``cart_not_found``)."
        ),
        tags=["Cart"],
        parameters=GUEST_CART_HEADERS,
    ),
    "remove_coupon": ActionConfig(
        response=CartSerializer,
        operation_id="removeCartCoupon",
        summary=_("Remove the applied coupon code from the cart"),
        tags=["Cart"],
        parameters=CART_TOKEN_HEADERS,
    ),
    "agent_token": ActionConfig(
        response=CartAgentTokenResponseSerializer,
        operation_id="createCartAgentToken",
        summary=_("Mint a cart token for the shopping assistant"),
        description=_(
            "Mint a short-lived token that lets the shopping assistant act "
            "on the signed-in shopper's own cart: read it, add, update and "
            "remove items, apply and remove coupons. Nothing else: not "
            "payment, stock reservation, checkout or deleting the cart. "
            "Send it as the ``X-Cart-Token`` header. It stops working when "
            "it expires or the shopper signs out; mint a new one when a "
            "call is refused with 401."
        ),
        tags=["Cart"],
    ),
    "list_coupons": ActionConfig(
        response=CartCouponSerializer,
        many=True,
        # A deliberately unpaginated array: the picker is one modal of
        # at most ``CouponPickerService.MAX_COUPONS`` rows, and a page
        # boundary inside it would hide the coupon a shopper came for.
        paginated=False,
        operation_id="listCartCoupons",
        summary=_("List the coupons available for this cart"),
        description=_(
            "Every coupon the shopper may be offered — the codes the "
            "store advertises publicly, plus the personal coupons "
            "assigned to the signed-in customer — each pre-judged "
            "against the cart as it stands. ``eligible`` is exactly "
            "what applying the code would do, so a disabled row and a "
            "refusal at apply time can never disagree; ``reason`` "
            "carries the ACP discount vocabulary and "
            "``discountAmount`` what the code would take off right "
            "now. Empty when the store has promotions disabled."
        ),
        tags=["Cart"],
        parameters=CART_TOKEN_HEADERS,
    ),
}
