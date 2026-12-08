from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers

from core.utils.email import is_disposable_domain
from country import address as address_rules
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

    def validate(self, attrs):
        """An address edit passes the same rules as checkout.

        Judged only when the payload changes the address, so editing an
        old order's notes does not demand a fix to an address that
        predates the rules. The country and region are not editable at
        all: see ``PRICED_ADDRESS_FIELDS``. Nor is any delivery-address
        field of a pickup-point order (``Order.SHIPPING_ADDRESS_FIELDS``):
        its address is its point's, from the carrier's catalogue
        (``OrderCreateFromCartSerializer._deliver_to_pickup_point``), and a
        street, a floor or a line 2 written over it would reach the
        courier's voucher; a change of point is staff work. A pickup
        point's street line may name no number, so only an order delivered
        to the buyer needs one.
        """
        pickup = (
            self.instance is not None
            and self.instance.shipping_kind == ShippingKind.PICKUP_POINT
        )
        locked = {
            field: [
                _(
                    "This can't change once the order is placed: the "
                    "shipping cost and VAT were priced for it."
                )
            ]
            for field in self._changed(attrs, self.PRICED_ADDRESS_FIELDS)
        }
        if pickup:
            locked.update(
                {
                    field: [
                        _(
                            "A pickup-point order is delivered to its "
                            "point's address, which can't be changed."
                        )
                    ]
                    for field in self._changed(
                        attrs, Order.SHIPPING_ADDRESS_FIELDS
                    )
                }
            )
        if locked:
            raise serializers.ValidationError(locked, code="order_field_locked")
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

    #: The delivery country and region drive the shipping cost and the VAT,
    #: both stamped on the order when it was priced (and, for an online
    #: order, charged). Changing either afterwards moved the destination
    #: without repricing it, so the amount paid no longer matched what the
    #: order costs. The rest of the address stays editable: it reprices
    #: nothing.
    PRICED_ADDRESS_FIELDS = ("country", "region")

    def _changed(self, attrs, fields) -> list[str]:
        """The ``fields`` this payload sets to a value the order lacks."""
        if self.instance is None:
            return []
        return [
            field
            for field in fields
            if field in attrs and attrs[field] != getattr(self.instance, field)
        ]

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
