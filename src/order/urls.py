from django.urls import path

from order.views.item import OrderItemViewSet
from order.views.order.viewset import OrderViewSet
from order.views.withdrawal import OrderWithdrawalViewSet

urlpatterns = [
    # Order endpoints
    path(
        "order",
        OrderViewSet.as_view({"get": "list", "post": "create"}),
        name="order-list",
    ),
    path(
        "order/<int:pk>",
        OrderViewSet.as_view(
            {
                "get": "retrieve",
                "put": "update",
                "patch": "partial_update",
                "delete": "destroy",
            }
        ),
        name="order-detail",
    ),
    path(
        "order/lookup",
        OrderViewSet.as_view({"post": "lookup"}),
        name="order-lookup",
    ),
    path(
        "order/withdrawal/lookup",
        OrderWithdrawalViewSet.as_view({"post": "lookup"}),
        name="order-withdrawal-lookup",
    ),
    path(
        "order/withdrawal",
        OrderWithdrawalViewSet.as_view({"post": "create"}),
        name="order-withdrawal-create",
    ),
    path(
        "order/<int:pk>/withdrawal-eligibility",
        OrderWithdrawalViewSet.as_view({"get": "eligibility_for_order"}),
        name="order-withdrawal-eligibility",
    ),
    path(
        "order/<int:pk>/withdrawals",
        OrderWithdrawalViewSet.as_view({"get": "list_for_order"}),
        name="order-withdrawals",
    ),
    path(
        "order/uuid/<uuid:uuid>",
        OrderViewSet.as_view({"get": "retrieve_by_uuid"}),
        name="order-retrieve-by-uuid",
    ),
    path(
        "order/<int:pk>/create_checkout_session",
        OrderViewSet.as_view({"post": "create_checkout_session"}),
        name="order-create-checkout-session",
    ),
    path(
        "order/<int:pk>/payment_status",
        OrderViewSet.as_view({"get": "payment_status"}),
        name="order-payment-status",
    ),
    path(
        "order/<int:pk>/cancel",
        OrderViewSet.as_view({"post": "cancel"}),
        name="order-cancel",
    ),
    path(
        "order/<int:pk>/invoice",
        OrderViewSet.as_view({"get": "invoice"}),
        name="order-invoice",
    ),
    path(
        "order/<int:pk>/invoice/download",
        OrderViewSet.as_view({"get": "invoice_download"}),
        name="order-invoice-download",
    ),
    path(
        "order/<int:pk>/specimen/download",
        OrderViewSet.as_view({"get": "specimen_download"}),
        name="order-specimen-download",
    ),
    path(
        "order/<int:pk>/reorder",
        OrderViewSet.as_view({"post": "reorder"}),
        name="order-reorder",
    ),
    path(
        "order/<int:pk>/add_tracking",
        OrderViewSet.as_view({"post": "add_tracking"}),
        name="order-add-tracking",
    ),
    path(
        "order/<int:pk>/update_status",
        OrderViewSet.as_view({"post": "update_status"}),
        name="order-update-status",
    ),
    path(
        "order/<int:pk>/shipment_cancel",
        OrderViewSet.as_view({"post": "shipment_cancel"}),
        name="order-shipment-cancel",
    ),
    path(
        "order/<int:pk>/shipment_label",
        OrderViewSet.as_view({"get": "shipment_label"}),
        name="order-shipment-label",
    ),
    path(
        "order/my_orders",
        OrderViewSet.as_view({"get": "my_orders"}),
        name="order-my-orders",
    ),
    path(
        "order/viva_return",
        OrderViewSet.as_view({"get": "viva_return"}),
        name="order-viva-return",
    ),
    path(
        "order-items",
        OrderItemViewSet.as_view({"get": "list"}),
        name="order-item-list",
    ),
    path(
        "order-items/<int:pk>",
        OrderItemViewSet.as_view({"get": "retrieve"}),
        name="order-item-detail",
    ),
    path(
        "order-items/<int:pk>/restock",
        OrderItemViewSet.as_view({"post": "restock"}),
        name="order-item-restock",
    ),
]
