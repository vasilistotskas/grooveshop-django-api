from typing import cast

from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail

from core.utils.email import is_disposable_domain
from country import address as address_rules
from order import edit_rules
from order.models.order import Order
from order.serializers.item import (
    OrderItemCreateSerializer,
)
from shipping.enum import ShippingKind


class OrderWriteSerializer(serializers.ModelSerializer[Order]):
    # Read-only: this serializer is wired to ``update``/``partial_update``
    # only, and ``update()`` deliberately discards ``items`` because a
    # line carries a committed stock movement and a price snapshot
    # (G0222). Leaving the field writable meant PUT — the shape
    # OrderDetailSerializer hands back — demanded a payload it would throw
    # away AND gated on live stock for products it would never touch, so
    # an address edit was impossible once any line had sold out.
    items = OrderItemCreateSerializer(many=True, read_only=True)
    amount_due = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    shipping_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    payment_method_fee = MoneyField(
        max_digits=11, decimal_places=2, read_only=True
    )
    total_price_items = MoneyField(
        max_digits=11, decimal_places=2, read_only=True
    )
    total_price_extra = MoneyField(
        max_digits=11, decimal_places=2, read_only=True
    )
    phone = PhoneNumberField()

    def validate_email(self, value: str) -> str:
        if not value:
            raise serializers.ValidationError(
                _("Email is required."), code="email_required"
            )

        email_domain = value.split("@")[-1]
        if is_disposable_domain(email_domain):
            raise serializers.ValidationError(
                _("Try using a different email address."),
                code="email_disposable",
            )
        return value

    def to_internal_value(self, data):
        """A required delivery field sent blank is refused by its field
        before ``validate()`` runs, with no sight of the order. Where the
        order no longer lets that field change (a voucher, or a pickup
        point's address), the refusal of ``validate()`` is the answer
        (``order.edit_rules``), not "may not be blank"."""
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError as exc:
            detail = cast(dict[str, list[ErrorDetail]], exc.detail)
            cleared = [
                field
                for field, errors in detail.items()
                if field in edit_rules.DELIVERY_FIELDS
                and any(error.code in ("blank", "null") for error in errors)
            ]
            if not cleared:
                raise
            locked = edit_rules.delivery_errors(
                cast(Order, self.instance), dict.fromkeys(cleared, "")
            )
            if not locked:
                raise
            raise serializers.ValidationError(
                {
                    **detail,
                    **{
                        field: [
                            ErrorDetail(
                                str(message),
                                code=edit_rules.ORDER_FIELD_LOCKED,
                            )
                            for message in messages
                        ]
                        for field, messages in locked.items()
                    },
                },
                code=edit_rules.ORDER_FIELD_LOCKED,
            ) from exc

    def validate(self, attrs):
        """An address edit passes the same rules as checkout.

        Judged only when the payload changes the address, so editing an
        old order's notes does not demand a fix to an address that
        predates the rules. What may not change at all (the country and
        region, the delivery address of an order that has a courier
        voucher, the point's address of a pickup-point order) is
        ``order.edit_rules``, the same rules the admin form answers to.
        A pickup point's street line may name no number, so only an order
        delivered to the buyer needs one.
        """
        # Wired to ``update``/``partial_update`` only: there is an order.
        order = cast(Order, self.instance)
        pickup = order.shipping_kind == ShippingKind.PICKUP_POINT
        locked = edit_rules.delivery_errors(order, attrs)
        if locked:
            raise serializers.ValidationError(
                locked, code=edit_rules.ORDER_FIELD_LOCKED
            )
        if (
            not pickup
            and "street_number" in attrs
            and not attrs["street_number"].strip()
        ):
            raise serializers.ValidationError(
                {
                    "street_number": [
                        self.fields["street_number"].error_messages["blank"]
                    ]
                },
                code="blank",
            )
        errors = address_rules.address_update_errors(attrs, self.instance)
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def update(self, instance, validated_data):
        # Order line items are immutable after creation: each carries a
        # committed stock reservation/deduction and a price snapshot.
        # Deleting + recreating them here (owner-reachable via PUT/PATCH)
        # bypassed ALL stock accounting and total recomputation, letting a
        # customer silently corrupt inventory and order totals (G0222). We
        # drop any ``items`` from the payload and update only the editable
        # scalar fields; changing what was ordered goes through the
        # dedicated refund/cancel service flows, not a raw serializer write.
        validated_data.pop("items", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        return instance

    class Meta:
        model = Order
        fields = (
            "user",
            "country",
            "region",
            "floor",
            "location_type",
            "street",
            "street_number",
            "address_line_2",
            "pay_way",
            "status",
            "first_name",
            "last_name",
            "email",
            "zipcode",
            "city",
            "phone",
            "amount_due",
            "customer_notes",
            "items",
            "shipping_price",
            "payment_method_fee",
            "total_price_items",
            "total_price_extra",
            "document_type",
            "payment_id",
            "payment_status",
            "payment_method",
            "tracking_number",
            "shipping_carrier",
        )
        read_only_fields = (
            # Identity + routing + document fields are immutable via this
            # (owner-reachable) PUT/PATCH serializer. It does a raw
            # ``setattr`` mass-assign with no per-field authorization, so a
            # writable ``user`` let an owner reassign their order to another
            # account (or null it to a guest), and a writable ``pay_way`` /
            # ``document_type`` bypassed the cross-field rules enforced at
            # creation (e.g. INVOICE requires billing_vat_id). Legitimate
            # edits to these go through the admin / dedicated service flows,
            # never a customer PUT. Address/contact fields stay writable.
            # (``amount_due`` is already read-only via its explicit field
            # declaration above, so it is intentionally not repeated here.)
            "user",
            "pay_way",
            "document_type",
            "shipping_price",
            "payment_method_fee",
            "total_price_items",
            "total_price_extra",
            "status",
            "payment_id",
            "payment_status",
            "payment_method",
            "tracking_number",
            "shipping_carrier",
        )
        extra_kwargs = {
            "user": {
                "help_text": _("User ID. Leave empty for guest orders."),
            },
            # Blank on a pickup order whose point's street line names no
            # number, which a PUT echoes back; ``validate`` requires one
            # for an order delivered to the buyer.
            "street_number": {"required": True, "allow_blank": True},
        }
