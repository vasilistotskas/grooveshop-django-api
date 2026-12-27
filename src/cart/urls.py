from django.urls import path

from cart.views.cart import CartViewSet
from cart.views.item import CartItemViewSet

urlpatterns = [
    path(
        "cart",
        CartViewSet.as_view(
            {
                "get": "retrieve",
                "put": "update",
                "patch": "partial_update",
                "delete": "destroy",
            }
        ),
        name="cart-detail",
    ),
    path(
        "cart/list",
        CartViewSet.as_view({"get": "list"}),
        name="cart-list",
    ),
    path(
        "cart/reserve-stock",
        CartViewSet.as_view({"post": "reserve_stock"}),
        name="cart-reserve-stock",
    ),
    path(
        "cart/release-reservations",
        CartViewSet.as_view({"post": "release_reservations"}),
        name="cart-release-reservations",
    ),
    path(
        "cart/agent-token",
        CartViewSet.as_view({"post": "agent_token"}),
        name="cart-agent-token",
    ),
    path(
        "cart/claim",
        CartViewSet.as_view({"post": "claim"}),
        name="cart-claim",
    ),
    path(
        "cart/checkout-reminder",
        CartViewSet.as_view(
            {
                "post": "request_checkout_reminder",
                "delete": "withdraw_checkout_reminder",
            }
        ),
        name="cart-checkout-reminder",
    ),
    path(
        "cart/quote",
        CartViewSet.as_view({"post": "quote"}),
        name="cart-quote",
    ),
    path(
        "cart/coupon",
        CartViewSet.as_view(
            {"post": "apply_coupon", "delete": "remove_coupon"}
        ),
        name="cart-coupon",
    ),
    path(
        "cart/coupons",
        CartViewSet.as_view({"get": "list_coupons"}),
        name="cart-coupons",
    ),
    path(
        "cart/item",
        CartItemViewSet.as_view(
            {"get": "list", "post": "create", "put": "replace"}
        ),
        name="cart-item-list",
    ),
    path(
        "cart/item/<int:pk>",
        CartItemViewSet.as_view(
            {
                "get": "retrieve",
                "put": "update",
                "patch": "partial_update",
                "delete": "destroy",
            }
        ),
        name="cart-item-detail",
    ),
]
