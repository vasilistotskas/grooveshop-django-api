from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from core.api.url_field import WebURLField
from order.enum.cancel_error import OrderCancelErrorType
from order.enum.status import OrderStatus


class AddTrackingSerializer(serializers.Serializer):
    tracking_number = serializers.CharField(max_length=100)
    shipping_carrier = serializers.CharField(max_length=50)


class UpdateStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=OrderStatus.choices)
    drop_voucher_request = serializers.BooleanField(
        default=False,
        help_text=_(
            "Ship the order although its courier voucher is still to come: "
            "none is requested for it afterwards."
        ),
    )


class CreateCheckoutSessionRequestSerializer(serializers.Serializer):
    success_url = WebURLField(required=True)
    cancel_url = WebURLField(required=True)
    customer_email = serializers.EmailField(required=False)
    customer_id = serializers.CharField(required=False)
    description = serializers.CharField(required=False, max_length=500)


class CreateCheckoutSessionResponseSerializer(serializers.Serializer):
    session_id = serializers.CharField()
    checkout_url = WebURLField()
    status = serializers.CharField()
    amount = serializers.CharField()
    currency = serializers.CharField()
    provider = serializers.CharField()
    expires_at = serializers.DateTimeField(
        help_text=(
            "When this payment link stops being payable: the expiry the "
            "provider applied, which the order keeps as "
            "paymentHoldExpiresAt."
        )
    )


class PaymentStatusResponseSerializer(serializers.Serializer):
    payment_id = serializers.CharField()
    status = serializers.CharField()
    raw_status = serializers.CharField(required=False)
    provider = serializers.CharField()
    amount = serializers.DecimalField(
        max_digits=10, decimal_places=2, required=False
    )
    currency = serializers.CharField(required=False)
    created = serializers.IntegerField(required=False)
    last_updated = serializers.DateTimeField(required=False, allow_null=True)
    error = serializers.CharField(required=False)


class VivaReturnOrderResponseSerializer(serializers.Serializer):
    """A Smart Checkout return that resolved to an order (PII-free)."""

    kind = serializers.ChoiceField(choices=[("order", "order")])
    id = serializers.IntegerField()
    uuid = serializers.UUIDField()
    status = serializers.CharField()
    payment_status = serializers.CharField()


class VivaReturnGiftCardPurchaseResponseSerializer(serializers.Serializer):
    """A Smart Checkout return that resolved to a gift-card PURCHASE.

    Purchases share the static return URL with orders but are not orders.
    """

    kind = serializers.ChoiceField(
        choices=[("gift_card_purchase", "gift_card_purchase")]
    )
    purchase_uuid = serializers.UUIDField()
    purchase_status = serializers.CharField()


class CancelOrderRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        help_text="Reason for canceling the order",
    )
    refund_payment = serializers.BooleanField(
        default=True,
        help_text="Whether to automatically refund the payment if the order is paid",
    )


class ShipmentCancelRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(
        max_length=500,
        required=False,
        allow_blank=True,
        default="",
        help_text=_("Optional reason for canceling the shipment."),
    )


class ReorderItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    requested_quantity = serializers.IntegerField()
    added_quantity = serializers.IntegerField(required=False, default=0)
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class ReorderResponseSerializer(serializers.Serializer):
    cart_id = serializers.IntegerField(allow_null=True)
    added_items = ReorderItemSerializer(many=True)
    skipped_items = ReorderItemSerializer(many=True)


class OrderCancelErrorDetailSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=OrderCancelErrorType.choices,
        help_text=_(
            "Stable code for why the cancel was refused. Branch on this, "
            "never on ``detail``, which is in the request's language."
        ),
    )


class OrderCancelErrorSerializer(serializers.Serializer):
    """The 400 and 503 body of ``POST /order/{id}/cancel``.

    A refusal the order service types carries ``error.type``
    (``courier_unreachable`` is the 503); any other refusal (the order's
    status no longer allows a cancel) is ``detail`` alone, which is why
    ``error`` is optional.
    """

    detail = serializers.CharField(required=False)
    code = serializers.CharField(
        required=False, help_text=_("The same value as ``error.type``.")
    )
    error = OrderCancelErrorDetailSerializer(required=False)


class PaymentProviderErrorSerializer(serializers.Serializer):
    """The 400 body of creating a checkout session when the payment
    provider fails.

    ``error`` is the provider call's own result (its keys vary by
    provider). The same action also refuses with a plain error and a
    field-error map; the schema hook adds both variants.
    """

    detail = serializers.CharField()
    code = serializers.CharField(
        help_text=_("Stable error code: ``checkout_session_failed``."),
    )
    error = serializers.DictField(
        help_text=_("The payment provider's result for the failed call."),
    )
