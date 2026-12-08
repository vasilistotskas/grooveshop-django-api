from collections.abc import Callable

from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from drf_spectacular.extensions import OpenApiSerializerFieldExtension
from drf_spectacular.utils import extend_schema_field
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers
from rest_framework.relations import PrimaryKeyRelatedField

from country.models import Country
from order.models.attribution import OrderAttribution
from order.models.order import Order
from order.serializers.item import (
    OrderItemDetailSerializer,
)
from pay_way.enum.pay_way import PayWayEnum
from pay_way.enum.settlement import PaySettlement
from pay_way.models import PayWay
from region.models import Region
from shipping.enum import ShippingKind
from shipping.interfaces import (
    OrderShipmentField,
    ShippingCarrierInterface,
)

#: The tracking pages of the couriers staff record by hand, no carrier of
#: ours (``Order.shipping_carrier`` typed into the admin); a registered
#: carrier names its own (``tracking_url_template``).
OTHER_COURIER_TRACKING_URLS: dict[str, str] = {
    "elta": "https://www.elta.gr/en/tracking?code={number}",
    "speedex": "https://www.speedex.gr/en/track-and-trace/?p_code={number}",
    "dhl": "https://www.dhl.com/en/express/tracking.html?AWB={number}",
    "fedex": "https://www.fedex.com/fedextrack/?trknbr={number}",
}


class CarrierShipmentField(serializers.Field):
    """A carrier's own field on the order detail (``order_shipment_field``):
    the shipment payload when the order ships with that carrier, else
    null. Typed in the schema by the carrier's detail serializer.

    *payload* is the detail serializer's
    :meth:`OrderDetailSerializer.serialized_shipment`, so this field and
    the generic ``shipment`` share one computation per order.
    """

    def __init__(
        self,
        carrier: ShippingCarrierInterface,
        spec: OrderShipmentField,
        payload: Callable[[Order], dict | None],
    ) -> None:
        self.carrier_code = carrier.code
        self.shipment_serializer = spec.serializer
        self.payload = payload
        super().__init__(source="*", read_only=True, help_text=spec.help_text)

    def to_representation(self, value: Order) -> dict | None:
        provider = getattr(value, "shipping_provider", None)
        if provider is None or provider.code != self.carrier_code:
            return None
        return self.payload(value)


class CarrierShipmentFieldExtension(OpenApiSerializerFieldExtension):
    """The schema of a :class:`CarrierShipmentField`: its carrier's
    detail serializer, nullable, as ``extend_schema_field`` gives a method
    field."""

    target_class = "order.serializers.order.CarrierShipmentField"

    def map_serializer_field(self, auto_schema, direction):
        return auto_schema._map_serializer_field(
            self.target.shipment_serializer(allow_null=True), direction
        )


class OrderAttributionSerializer(serializers.ModelSerializer[OrderAttribution]):
    """Where the order came from, as its attribution was classified."""

    class Meta:
        model = OrderAttribution
        fields = ("source_type", "source", "medium", "campaign")
        read_only_fields = fields


class OrderDeliveryMethodSerializer(serializers.Serializer):
    provider_code = serializers.CharField(allow_null=True)
    provider_name = serializers.CharField(allow_null=True)
    kind = serializers.ChoiceField(choices=ShippingKind.choices)


class OrderSerializer(serializers.ModelSerializer[Order]):
    items = OrderItemDetailSerializer(many=True)
    country = PrimaryKeyRelatedField(
        queryset=Country.objects.all(), allow_null=True
    )
    region = PrimaryKeyRelatedField(
        queryset=Region.objects.all(), allow_null=True
    )
    pay_way = PrimaryKeyRelatedField(
        queryset=PayWay.objects.all(), allow_null=True
    )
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
    status_display = serializers.SerializerMethodField(
        "get_status_display",
        help_text=(
            "Label for ``status``, rendered by the frontend instead of "
            "the raw enum value. In the request's language: "
            "``X-Language``, then ``X-Locale``, then "
            "``Accept-Language``, falling back to the default language "
            "(``core.middleware.locale.RequestLanguageMiddleware``)."
        ),
    )
    payment_status_display = serializers.SerializerMethodField(
        "get_payment_status_display",
        help_text=(
            "Label for ``payment_status`` (mirrors ``status_display``), "
            "rendered by the frontend instead of the raw enum value. In "
            "the request's language: ``X-Language``, then "
            "``X-Locale``, then ``Accept-Language``, falling back to the "
            "default language "
            "(``core.middleware.locale.RequestLanguageMiddleware``)."
        ),
    )
    pay_way_key = serializers.ChoiceField(
        choices=PayWayEnum.choices,
        allow_blank=True,
        read_only=True,
        help_text=(
            "Which payment method the shopper chose, as the "
            "``PayWayEnum`` key — the storefront's label for the order. "
            "Deliberately the KEY and not a rendered string: the "
            "storefront owns the label map for payment methods, so the "
            "key is stable across languages and the label follows the "
            "page. Snapshotted on the order, so it survives the "
            "PayWay row being deleted (``SET_NULL``) or its key "
            "renamed. EMPTY when the order has no pay way — "
            "``allow_blank`` is load-bearing, without it the generated "
            "client schema rejects those orders outright."
        ),
    )
    is_online_payment = serializers.SerializerMethodField(
        help_text=(
            "True when the order's PayWay charges the shopper online "
            "(Stripe, Viva); false for cash-on-delivery / bank "
            "transfer. Surfaced on both list + detail so both views "
            "can suppress misleading 'outstanding amount' warnings "
            "for COD orders where the shopper intentionally paid €0 "
            "at checkout."
        ),
    )
    is_collected_on_delivery = serializers.SerializerMethodField(
        help_text=(
            "True when the carrier collects the money from the shopper "
            "rather than the store — cash or card to a courier at "
            "the door, OR paid to the carrier before pickup (BOX "
            "NOW Αντικαταβολή, marketed in English as PAY ON THE "
            "GO, which sends a payment link once the parcel "
            "reaches the locker). "
            "``is_online_payment`` cannot answer this: it is false for "
            "bank transfer too, where the shopper pays us directly and "
            "nothing is owed on delivery. The storefront needs the "
            "distinction to show a collect-on-delivery order a green "
            "'your order is placed, pay on delivery' panel instead of "
            "the amber 'payment is processing' warning, which would "
            "otherwise sit there for days (measured ACS remittance lag "
            "is ~4 days)."
        ),
    )
    delivery_method = serializers.SerializerMethodField(
        help_text=(
            "How the order is delivered: the carrier (code and display "
            "name, null for a legacy order handled outside any provider) "
            "and the generic fulfilment kind (home delivery or pickup "
            "point). On the list too, so order history can label a row "
            "without opening it."
        )
    )
    can_be_canceled = serializers.BooleanField(
        source="can_be_canceled_by_customer",
        read_only=True,
        help_text=_(
            "Whether the customer can cancel the order now: its status "
            "allows it and the courier has not yet taken the parcel. "
            "Read from local data, so the cancel request itself still "
            "asks the courier and can be refused with "
            "``error.type`` ``parcel_with_courier``."
        ),
    )
    is_paid = serializers.BooleanField(read_only=True)
    attribution = OrderAttributionSerializer(
        read_only=True,
        allow_null=True,
        help_text=(
            "Where the shopper came from. Null for an order placed "
            "before attribution was recorded."
        ),
    )

    @extend_schema_field({"type": "string"})
    def get_status_display(self, order: Order) -> str:
        return order.get_status_display()

    @extend_schema_field({"type": "string"})
    def get_payment_status_display(self, order: Order) -> str:
        return order.get_payment_status_display()

    @extend_schema_field(OrderDeliveryMethodSerializer)
    def get_delivery_method(self, order: Order) -> dict[str, str | None]:
        provider = order.shipping_provider
        return {
            "provider_code": provider.code if provider else None,
            "provider_name": provider.name if provider else None,
            "kind": order.shipping_kind,
        }

    @extend_schema_field({"type": "boolean"})
    def get_is_online_payment(self, order: Order) -> bool:
        pay_way = getattr(order, "pay_way", None)
        return bool(
            pay_way
            and PaySettlement(pay_way.settlement) == PaySettlement.ONLINE
        )

    @extend_schema_field({"type": "boolean"})
    def get_is_collected_on_delivery(self, order: Order) -> bool:
        # Delegates to the model property so the definition of "the
        # carrier collects this" lives in exactly one place — the same
        # place ACS and BoxNow read when deciding a voucher's amount.
        pay_way = getattr(order, "pay_way", None)
        return bool(pay_way and pay_way.is_collected_on_delivery)

    class Meta:
        model = Order
        fields = (
            "id",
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
            "status_display",
            "status_updated_at",
            "first_name",
            "last_name",
            "email",
            "zipcode",
            "city",
            "phone",
            "customer_notes",
            "amount_due",
            "items",
            "shipping_price",
            "payment_method_fee",
            "document_type",
            # B2B billing identity — read-side so the storefront's
            # order history and the admin can render the invoice block.
            "billing_vat_id",
            "billing_country",
            "billing_company_name",
            "billing_tax_office",
            "billing_activity",
            "billing_street",
            "billing_street_number",
            "billing_city",
            "billing_zipcode",
            "created_at",
            "updated_at",
            "uuid",
            "total_price_items",
            "total_price_extra",
            "discount_amount",
            "loyalty_discount",
            "gift_card_amount",
            "full_address",
            "payment_id",
            "payment_status",
            "payment_status_display",
            "payment_method",
            "pay_way_key",
            "is_online_payment",
            "is_collected_on_delivery",
            "delivery_method",
            "can_be_canceled",
            "is_paid",
            "attribution",
        )
        read_only_fields = (
            "id",
            "uuid",
            "amount_due",
            "shipping_price",
            "payment_method_fee",
            "billing_vat_id",
            "billing_country",
            "billing_company_name",
            "billing_tax_office",
            "billing_activity",
            "billing_street",
            "billing_street_number",
            "billing_city",
            "billing_zipcode",
            "total_price_items",
            "total_price_extra",
            "discount_amount",
            "loyalty_discount",
            "gift_card_amount",
            "created_at",
            "updated_at",
            "status_updated_at",
            "can_be_canceled",
            "is_paid",
            "is_online_payment",
            "is_collected_on_delivery",
            "delivery_method",
            "attribution",
            # Derived: ``Order.save()`` owns this column. Writable
            # would let a client pin a key that contradicts ``pay_way``
            # — ``_snapshot_pay_way_key`` only rewrites a snapshot when
            # the pay way itself changed, so a bogus value supplied
            # alongside an unchanged pay way would survive.
            "pay_way_key",
        )
        # Always present, and empty on a pickup order whose point's street
        # line names no number (``_deliver_to_pickup_point``).
        extra_kwargs = {
            "street_number": {"required": True, "allow_blank": True},
        }


class OrderLookupSerializer(serializers.Serializer):
    order_id = serializers.IntegerField(
        min_value=1,
        help_text=_("The order number the shopper was given."),
    )
    email = serializers.EmailField(
        required=False,
        max_length=255,
        help_text=_(
            "The email the order was placed with. Required unless the "
            "request carries the signed-in shopper's X-Cart-Token."
        ),
    )

    def validate(self, attrs):
        if "email" not in attrs and not self.context.get("has_owner"):
            raise serializers.ValidationError(
                {"email": _("Give the email the order was placed with.")},
                code="required",
            )
        return attrs
