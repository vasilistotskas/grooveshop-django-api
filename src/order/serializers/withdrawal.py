"""The request and response shapes of the withdrawal API
(``order.views.withdrawal``). The rules are ``order.withdrawals.service``'s;
these only check the shape of what was sent."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from order.models import OrderWithdrawal, OrderWithdrawalItem
from order.models.withdrawal import (
    WITHDRAWAL_LINES_MAX,
    WITHDRAWAL_REASON_MAX_LENGTH,
)


class OrderWithdrawalLookupSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(
        min_value=1,
        help_text=_("The order number the shopper was given."),
    )
    email = serializers.EmailField(
        max_length=255,
        help_text=_("The email the order was placed with."),
    )


class WithdrawableLineSerializer(serializers.Serializer):
    """One order line with units still open to a withdrawal
    (``order.withdrawals.service.WithdrawableLine``). Nothing else of the
    order: the public form answers with no more than it needs."""

    item = serializers.IntegerField(
        source="item.pk", help_text=_("The order line's id.")
    )
    name = serializers.CharField(source="item.product_name")
    quantity = serializers.IntegerField(
        help_text=_("Units still open to a withdrawal.")
    )


class OrderWithdrawalEligibilitySerializer(serializers.Serializer):
    deadline = serializers.DateField(
        allow_null=True,
        help_text=_(
            "The last day a statement can be sent. Empty while the order "
            "has not been delivered."
        ),
    )
    lines = WithdrawableLineSerializer(many=True)


class OrderWithdrawalLineRequestSerializer(serializers.Serializer):
    item = serializers.IntegerField(
        min_value=1, help_text=_("The order line's id.")
    )
    quantity = serializers.IntegerField(min_value=1)


class OrderWithdrawalCreateSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(
        min_value=1,
        help_text=_("The order number."),
    )
    email = serializers.EmailField(
        required=False,
        max_length=255,
        help_text=_(
            "The email the order was placed with. Required unless the "
            "order's signed-in owner sends the statement."
        ),
    )
    key = serializers.UUIDField(
        help_text=_(
            "A key the client makes once for this statement. Sending the "
            "same key again returns the statement it first recorded."
        ),
    )
    full_name = serializers.CharField(max_length=255)
    lines = serializers.ListSerializer(
        child=OrderWithdrawalLineRequestSerializer(),
        allow_empty=False,
        max_length=WITHDRAWAL_LINES_MAX,
    )
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=WITHDRAWAL_REASON_MAX_LENGTH,
        help_text=_("Optional: a reason is never required."),
    )

    def validate(self, attrs):
        if "email" not in attrs and not self.context["is_authenticated"]:
            raise serializers.ValidationError(
                {"email": _("Give the email the order was placed with.")},
                code="required",
            )
        return attrs


class OrderWithdrawalLineSerializer(serializers.ModelSerializer):
    item = serializers.IntegerField(source="order_item_id", read_only=True)
    name = serializers.CharField(
        source="order_item.product_name", read_only=True
    )

    class Meta:
        model = OrderWithdrawalItem
        fields = ("item", "name", "quantity")
        read_only_fields = fields


class OrderWithdrawalSerializer(serializers.ModelSerializer):
    """A statement as its sender reads it: no staff note."""

    order_id = serializers.IntegerField(read_only=True)
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    lines = OrderWithdrawalLineSerializer(
        source="items", many=True, read_only=True
    )

    class Meta:
        model = OrderWithdrawal
        fields = (
            "id",
            "order_id",
            "full_name",
            "email",
            "reason",
            "status",
            "status_display",
            "submitted_at",
            "lines",
        )
        read_only_fields = fields
