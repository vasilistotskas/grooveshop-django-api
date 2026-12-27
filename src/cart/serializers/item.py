from django.db.models import F
from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from cart.limits import require_new_line
from cart.models import Cart, CartItem
from cart.services import CartAttributionService
from order.checkout.attribution_service import OrderAttributionService
from order.inventory.reservations import StockReservations
from order.payments.unpaid_orders import ReplaceableOrders
from order.serializers.order_create import OrderAttributionInputSerializer
from product.models.product import Product
from product.serializers.per_unit import PricePerUnitSerializer
from product.serializers.product import ProductSerializer


def _refuse_beyond_stock(
    cart: Cart | None, product: Product, quantity: int
) -> None:
    """Refuse a line of *quantity* units the shopper cannot have.

    What the cart's own unpaid orders took is the cart's again, by the
    checkout's rule (``ReplaceableOrders``): the next checkout replaces
    them. What other carts hold is not
    (``CheckoutValidator.validate_cart_for_checkout``). Both are read only
    when the stock alone does not suffice. Best-effort UX
    gate; the authoritative oversell guard is
    ``StockReservations.reserve_stock``.
    """
    if quantity <= product.stock:
        return
    unreserved = StockReservations.get_available_stock(
        product.pk, exclude_session_id=None if cart is None else str(cart.uuid)
    )
    # Never less than the stock, up to which nothing is refused here.
    available = max(
        product.stock,
        unreserved + ReplaceableOrders(cart).units.get(product.pk, 0),
    )
    if quantity <= available:
        return
    raise serializers.ValidationError(
        _(
            "Not enough stock for '{product_name}'. Available: {product_stock}, Requested: {quantity}"
        ).format(
            product_name=product.safe_translation_getter(
                "name", any_language=True
            ),
            product_stock=available,
            quantity=quantity,
        ),
        code="insufficient_stock",
    )


class CartItemSerializer(serializers.ModelSerializer[CartItem]):
    cart_id = serializers.SerializerMethodField()
    product = ProductSerializer(read_only=True)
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
        fields = (
            "id",
            "cart_id",
            "product",
            "quantity",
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


class CartItemCreateSerializer(serializers.ModelSerializer[CartItem]):
    # The storefront's first-touch capture, the same shape and rules as
    # on order create. Read by ``CartAttributionService.capture`` only
    # when this add takes the cart from no lines to some. Absent means
    # no signal, classified like an order's: from the shopper's
    # User-Agent, else "direct" (the agent gateway sends none).
    attribution = OrderAttributionInputSerializer(
        required=False, write_only=True
    )

    def validate_quantity(self, value: int) -> int:
        if value <= 0:
            raise serializers.ValidationError(
                _("Quantity must be greater than zero."),
                code="quantity_not_positive",
            )
        if value > 999:
            raise serializers.ValidationError(
                _("Quantity cannot exceed 999."), code="quantity_too_large"
            )
        return value

    def validate(self, attrs: dict) -> dict:
        product = attrs.get("product")
        # Kept in the validated data: the stock check, the write and the
        # view's add-to-cart report all read this one number.
        quantity = attrs.setdefault("quantity", 1)

        if product:
            if not product.is_purchasable:
                raise serializers.ValidationError(
                    _("Product '{product_name}' is not available.").format(
                        product_name=product.safe_translation_getter(
                            "name", any_language=True
                        ),
                    ),
                    code="product_unavailable",
                )

            # Adding to an existing line stacks onto the current quantity
            # (create() does an F()-increment), so validate the RESULTING
            # total against stock — not just the incoming delta. Otherwise
            # a cart already holding N units silently exceeds available
            # stock and the shopper only finds out at checkout.
            cart = self.context.get("cart")
            existing_quantity = 0
            if cart is not None:
                existing_quantity = (
                    CartItem.objects.filter(cart=cart, product=product)
                    .values_list("quantity", flat=True)
                    .first()
                )
                if existing_quantity is None:
                    require_new_line(cart)
                    existing_quantity = 0
            _refuse_beyond_stock(cart, product, existing_quantity + quantity)
        return attrs

    def create(self, validated_data: dict) -> CartItem:
        cart = self.context.get("cart") or validated_data.get("cart")
        product = validated_data.get("product")
        quantity = validated_data["quantity"]

        if not cart:
            raise serializers.ValidationError(
                _("Cart is not provided."), code="cart_missing"
            )

        CartAttributionService.capture(
            cart,
            OrderAttributionService.classify_for_store(
                OrderAttributionService.input_from_request(
                    self.context["request"], validated_data.get("attribution")
                )
            ),
        )

        # Atomic upsert: the previous filter().first()→create() was a
        # check-then-act race — two concurrent add-to-cart calls for the same
        # product both saw "no row" and both INSERTed, so the second 500'd on
        # the (cart, product) unique constraint. get_or_create absorbs that
        # collision and the F() increment adds the quantity race-free (G0091).
        # The strip impression this add came from, if any. The latest
        # add wins on an existing line: it is the action that carried it.
        impression_id = validated_data.get("recommendation_impression_id")
        item, created = CartItem.objects.get_or_create(
            cart=cart,
            product=product,
            defaults={
                "quantity": quantity,
                "recommendation_impression_id": impression_id,
            },
        )
        if not created:
            stacked: dict = {"quantity": F("quantity") + quantity}
            if impression_id is not None:
                stacked["recommendation_impression_id"] = impression_id
            CartItem.objects.filter(pk=item.pk).update(**stacked)
            item.refresh_from_db(
                fields=["quantity", "recommendation_impression_id"]
            )
        return item

    class Meta:
        model = CartItem
        fields = (
            "product",
            "quantity",
            "recommendation_impression_id",
            "attribution",
        )


class CartItemUpdateSerializer(serializers.ModelSerializer[CartItem]):
    def validate_quantity(self, value: int) -> int:
        if value <= 0:
            raise serializers.ValidationError(
                _("Quantity must be greater than zero."),
                code="quantity_not_positive",
            )
        if value > 999:
            raise serializers.ValidationError(
                _("Quantity cannot exceed 999."), code="quantity_too_large"
            )
        return value

    def validate(self, attrs: dict) -> dict:
        line = self.instance
        # Keeping or lowering a quantity asks for no unit the line did not
        # already have, so it is never refused for stock.
        if line is not None and attrs.get("quantity", 0) > line.quantity:
            _refuse_beyond_stock(line.cart, line.product, attrs["quantity"])
        return attrs

    def update(self, instance: CartItem, validated_data: dict) -> CartItem:
        quantity = validated_data.get("quantity", instance.quantity)
        instance.quantity = quantity
        # A quantity bump that came from a strip carries its impression
        # the same way an add does; an update without one leaves the
        # line's attribution as it was.
        if validated_data.get("recommendation_impression_id") is not None:
            instance.recommendation_impression_id = validated_data[
                "recommendation_impression_id"
            ]
        instance.save()
        return instance

    class Meta:
        model = CartItem
        fields = ("quantity", "recommendation_impression_id")
