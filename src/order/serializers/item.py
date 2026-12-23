from django.db.models import Manager, Prefetch, prefetch_related_objects
from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from rest_framework import serializers

from order.managers.order import line_products
from order.models.item import RESTOCK_REASON_MAX_LENGTH, OrderItem
from product.serializers.product import ProductSerializer


class OrderItemSerializer(serializers.ModelSerializer[OrderItem]):
    price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    total_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)

    class Meta:
        model = OrderItem
        fields = (
            "id",
            "uuid",
            "order",
            "product",
            "product_name",
            "sku",
            "price",
            "quantity",
            "is_refunded",
            "refunded_quantity",
            "net_quantity",
            "total_price",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "uuid",
            "product_name",
            "sku",
            "created_at",
            "updated_at",
            "total_price",
            "is_refunded",
            "refunded_quantity",
            "net_quantity",
        )


# An order just placed, changed or canceled is answered with lines nothing
# prefetched, so their products are read here as ``OrderQuerySet.for_detail``
# reads them: once, whatever the lines. Does nothing for lines that come with
# theirs. A comment, not a docstring: drf-spectacular would publish it.
class _LinesWithTheirProducts(serializers.ListSerializer):
    def to_representation(self, data):
        lines = list(data.all() if isinstance(data, Manager) else data)
        prefetch_related_objects(
            lines, Prefetch("product", queryset=line_products())
        )
        return super().to_representation(lines)


class OrderItemDetailSerializer(OrderItemSerializer):
    product = ProductSerializer(read_only=True)
    refunded_amount = MoneyField(
        max_digits=11, decimal_places=2, read_only=True
    )
    net_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)

    class Meta(OrderItemSerializer.Meta):
        list_serializer_class = _LinesWithTheirProducts
        fields = (
            *OrderItemSerializer.Meta.fields,
            "original_quantity",
            "refunded_amount",
            "net_price",
            "sort_order",
            "notes",
        )
        read_only_fields = (
            *OrderItemSerializer.Meta.read_only_fields,
            "original_quantity",
            "refunded_amount",
            "net_price",
            "sort_order",
        )


class OrderTrackingItemSerializer(OrderItemSerializer):
    """An order line as an order lookup shows it: what was sold, under the
    name and SKU it was sold under, and its total."""

    class Meta(OrderItemSerializer.Meta):
        fields = ("product_name", "sku", "quantity", "total_price")
        read_only_fields = fields


class OrderItemCreateSerializer(serializers.ModelSerializer[OrderItem]):
    class Meta:
        model = OrderItem
        fields = (
            "product",
            "quantity",
            "notes",
        )

    def validate_quantity(self, value: int) -> int:
        if value <= 0:
            raise serializers.ValidationError(
                _("Quantity must be a positive number."),
                code="quantity_not_positive",
            )
        return value

    def validate(self, attrs: dict) -> dict:
        product = attrs.get("product")
        quantity = attrs.get("quantity")

        if product and product.stock < quantity:
            raise serializers.ValidationError(
                {
                    "quantity": _(
                        "Not enough stock available. Only {product_stock} remaining."
                    ).format(
                        product_stock=product.stock,
                    )
                },
                code="insufficient_stock",
            )

        return attrs


class OrderItemRestockSerializer(serializers.Serializer):
    quantity = serializers.IntegerField(
        min_value=1,
        required=False,
        help_text=_(
            "Quantity returned and restocked. If not provided, every unit "
            "not yet restocked."
        ),
    )
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=RESTOCK_REASON_MAX_LENGTH,
        help_text=_("Optional reason for the return"),
    )

    def validate(self, attrs):
        item = self.context.get("item")
        quantity = attrs.get("quantity")

        if not item:
            raise serializers.ValidationError(
                _("Order item is required for restock operation"),
                code="order_item_required",
            )

        if quantity and quantity > item.quantity - item.refunded_quantity:
            raise serializers.ValidationError(
                _(
                    "Cannot restock more than the available quantity. Available: {available_quantity}"
                ).format(
                    available_quantity=item.quantity - item.refunded_quantity
                ),
                code="restock_exceeds_available",
            )

        return attrs


class OrderItemRestockResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()
    item = OrderItemSerializer()
