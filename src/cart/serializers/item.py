from collections.abc import Iterable, Mapping
from typing import Any

from django.db.models import Manager
from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.request import Request

from cart.limits import quantity_refusal, require_list
from cart.lines import CartLines
from cart.models import Cart, CartItem
from core.utils.ids import MAX_ID
from order.checkout.attribution import ClassifiedAttribution
from order.checkout.attribution_service import OrderAttributionService
from order.inventory.reservations import StockReservations
from order.payments.unpaid_orders import ReplaceableOrders
from order.serializers.order_create import OrderAttributionInputSerializer
from product.models.product import Product
from product.serializers.per_unit import PricePerUnitSerializer
from product.serializers.product import ProductSerializer


def first_touch(
    request: Request, validated_data: Mapping[str, Any]
) -> ClassifiedAttribution:
    """Where the shopper of a write that may fill an empty cart came from."""
    return OrderAttributionService.classify_for_store(
        OrderAttributionService.input_from_request(
            request, validated_data.get("attribution")
        )
    )


# A comment, for a docstring becomes the API description of what extends it.
# The bounds of a line's ``quantity`` (``cart.limits``): an add's are of the
# units it adds, a change's of the line it changes.
class CartItemWriteSerializer(serializers.ModelSerializer[CartItem]):
    def validate_quantity(self, value: int) -> int:
        held = self.instance.quantity if self.instance else 0
        if refused := quantity_refusal(value, held=held):
            raise serializers.ValidationError(refused)
        return value


def replaceable_orders(
    context: Mapping[str, Any], cart: Cart
) -> ReplaceableOrders:
    """The unpaid orders the next checkout of *cart* replaces, read at most
    once for one answer: its lines and its promotions both ask."""
    assert isinstance(context, dict)
    return context.setdefault("_replaceable_orders", {}).setdefault(
        cart.pk, ReplaceableOrders(cart)
    )


def units_for(
    context: Mapping[str, Any], lines: Iterable[CartItem]
) -> dict[tuple[int, int], int]:
    """How many units its cart can have of each of *lines*, by cart and
    product (``StockReservations.units_for_carts``), read together whichever
    carts they are of. A line the answer shows twice says the same twice."""
    assert isinstance(context, dict)
    known: dict[tuple[int, int], int] = context.setdefault("_cart_units", {})
    unread: dict[Cart, list[tuple[Product, int]]] = {}
    for line in lines:
        if (line.cart_id, line.product_id) not in known:
            unread.setdefault(line.cart, []).append(
                (line.product, line.quantity)
            )
    if unread:
        read = StockReservations.units_for_carts(
            {
                cart: (asked, replaceable_orders(context, cart))
                for cart, asked in unread.items()
            }
        )
        known |= {
            (cart.pk, product_pk): number
            for cart, units in read.items()
            for product_pk, number in units.items()
        }
    return known


class CartLinesSerializer(serializers.ListSerializer):
    """Several lines, whose units are read together."""

    def to_representation(self, data: Any) -> list[Any]:
        lines = list(data.all() if isinstance(data, Manager) else data)
        units_for(self.context, lines)
        return super().to_representation(lines)


class CartItemSerializer(serializers.ModelSerializer[CartItem]):
    cart_id = serializers.SerializerMethodField()
    product = ProductSerializer(read_only=True)
    is_purchasable = serializers.BooleanField(
        source="product.is_purchasable",
        read_only=True,
        help_text=_(
            "Whether the store still sells the product. The checkout refuses "
            "a cart that holds one it does not."
        ),
    )
    available_quantity = serializers.SerializerMethodField(
        help_text=_(
            "How many units of the product this cart can have. The checkout "
            "refuses a line that asks for more. Units that other carts hold "
            "are left out. What the cart's own unpaid order holds is counted "
            "when the line needs it. Zero for a product that is not sold."
        ),
    )
    weight_info = serializers.SerializerMethodField(
        help_text=_("Weight information for shipping calculations")
    )
    price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    final_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    # Of ``final_price``; optional as on the product.
    price_per_unit = PricePerUnitSerializer(required=False, allow_null=True)
    discount_value = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    vat_value = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    total_price = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    total_discount_value = MoneyField(
        max_digits=11, decimal_places=2, read_only=True
    )

    def get_available_quantity(self, obj: CartItem) -> int:
        units = units_for(self.context, [obj])
        return units[obj.cart_id, obj.product_id]

    def get_cart_id(self, obj: CartItem) -> str:
        # Expose the guest-addressable UUID, not the sequential PK, so clients
        # persist an unguessable cart identifier (mirrors the X-Cart-Id flow).
        return str(obj.cart.uuid)

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "unit_weight": {"type": "number"},
                "total_weight": {"type": "number"},
                "weight_unit": {"type": "string"},
            },
            "required": ["unit_weight", "total_weight", "weight_unit"],
        }
    )
    def get_weight_info(self, obj: CartItem) -> dict:
        # Always an object. ``Product.weight`` is non-nullable with
        # ``default=zero_weight``, so it is never None — but
        # ``MeasureBase.__bool__`` is ``bool(self.standard)``, which makes
        # a zero weight FALSY. The old ``if product.weight:`` therefore
        # returned None for any product left at the default, while the
        # schema above declares all three keys required and non-nullable.
        # The generated client honours that: ``weightInfo`` is a bare
        # ``z.object({...})`` in zod.gen.ts, so a null failed validation
        # and ``parseDataAs`` rejected the WHOLE cart response — a 422 on
        # add-to-cart for a product nobody had weighed yet.
        #
        # Zero is a legitimate weight, not an absence. Reporting 0.0 keeps
        # the payload matching its declared contract; making the schema
        # nullable instead would only move the failure into the shipping
        # code that needs these numbers.
        product = obj.product
        return {
            "unit_weight": product.weight.value,
            "total_weight": product.weight.value * obj.quantity,
            "weight_unit": product.weight.unit,
        }

    class Meta:
        model = CartItem
        list_serializer_class = CartLinesSerializer
        fields = (
            "id",
            "cart_id",
            "product",
            "quantity",
            "is_purchasable",
            "available_quantity",
            "weight_info",
            "price",
            "final_price",
            "price_per_unit",
            "discount_value",
            "price_save_percent",
            "discount_percent",
            "vat_percent",
            "vat_value",
            "total_price",
            "total_discount_value",
            "created_at",
            "updated_at",
            "uuid",
        )
        read_only_fields = (
            "id",
            "cart_id",
            "product",
            "is_purchasable",
            "available_quantity",
            "weight_info",
            "price",
            "final_price",
            "discount_value",
            "price_save_percent",
            "discount_percent",
            "vat_percent",
            "vat_value",
            "total_price",
            "total_discount_value",
            "created_at",
            "updated_at",
            "uuid",
        )


class CartItemCreateSerializer(CartItemWriteSerializer):
    # The storefront's first-touch capture, the same shape and rules as
    # on order create. Read by ``CartAttributionService.capture`` only
    # when this add takes the cart from no lines to some. Absent means
    # no signal, classified like an order's: from the shopper's
    # User-Agent, else "direct" (the agent gateway sends none).
    attribution = OrderAttributionInputSerializer(
        required=False, write_only=True
    )

    def validate(self, attrs: dict) -> dict:
        # Kept in the validated data: the write and the view's add-to-cart
        # report both read this one number.
        attrs.setdefault("quantity", 1)
        return attrs

    def create(self, validated_data: dict) -> CartItem:
        return CartLines(self.context["cart"]).add(
            validated_data["product"],
            validated_data["quantity"],
            touch=first_touch(self.context["request"], validated_data),
            impression_id=validated_data.get("recommendation_impression_id"),
        )

    class Meta:
        model = CartItem
        fields = (
            "product",
            "quantity",
            "recommendation_impression_id",
            "attribution",
        )


class CartItemUpdateSerializer(CartItemWriteSerializer):
    def update(self, instance: CartItem, validated_data: dict) -> CartItem:
        return CartLines(self.context["cart"]).change(
            instance,
            validated_data.get("quantity", instance.quantity),
            impression_id=validated_data.get("recommendation_impression_id"),
        )

    class Meta:
        model = CartItem
        fields = ("quantity", "recommendation_impression_id")


class BoundedListSerializer(serializers.ListSerializer):
    """The lines of a whole new list, refused by its length before any of
    them is read."""

    def to_internal_value(self, data: Any) -> list[dict]:
        if isinstance(data, list):
            require_list(len(data))
        return super().to_internal_value(data)


class CartListLineSerializer(serializers.Serializer):
    """One line of the list. What the store refuses of it is judged for the
    whole list at once (``CartLines.replace``), so that one answer names every
    refused line."""

    product = serializers.IntegerField(
        min_value=1,
        max_value=MAX_ID,
        help_text=_("The product's id. Each product is in the list once."),
    )
    quantity = serializers.IntegerField(
        help_text=_("How many units of it the cart is to hold.")
    )

    class Meta:
        list_serializer_class = BoundedListSerializer


class CartListSerializer(serializers.Serializer):
    """The whole list of a cart (``PUT /cart/item``)."""

    items = CartListLineSerializer(
        many=True,
        help_text=_(
            "Every product the cart is to hold: one it holds that is not here "
            "is removed. An empty list empties the cart."
        ),
    )
    # As on an add, read only when the list fills an empty cart.
    attribution = OrderAttributionInputSerializer(
        required=False, write_only=True
    )
