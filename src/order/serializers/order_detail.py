import logging
from typing import ClassVar

from django.conf import settings
from drf_spectacular.utils import extend_schema_field
from phonenumber_field.serializerfields import PhoneNumberField
from rest_framework import serializers

from ga4_mp.figures import PurchaseFigures, purchase_figures
from loyalty.services import LoyaltyService
from order.accounting.invoicing import specimen_available
from order.checkout.discounts import DiscountSnapshotMismatch
from order.couriers import loaded_parcel_number, tracking_url
from order.enum.status import OrderStatus, PaymentStatus
from order.models.order import Order
from order.payments.payment_hold import (
    awaiting_payment,
    awaits_payment_review,
    decided_by,
    hold_ends,
)
from order.serializers.item import (
    OrderItemDetailSerializer,
    OrderTrackingItemSerializer,
)
from order.serializers.order import (
    CarrierShipmentField,
    OrderSerializer,
)
from shipping.interfaces import (
    providers_by_field_rank,
)
from shipping.services import ShippingService

logger = logging.getLogger(__name__)


class AnalyticsPurchaseItemSerializer(serializers.Serializer):
    """One line of ``analyticsPurchase.items`` (GA4 ``purchase`` shape)."""

    item_id = serializers.CharField()
    item_name = serializers.CharField()
    quantity = serializers.IntegerField()
    price = serializers.FloatField()
    discount = serializers.FloatField(required=False)


class AnalyticsPurchaseSerializer(serializers.Serializer):
    """GA4 ``purchase`` figures shared by the storefront tag and server MP."""

    currency = serializers.CharField()
    value = serializers.FloatField()
    tax = serializers.FloatField()
    shipping = serializers.FloatField()
    items = AnalyticsPurchaseItemSerializer(many=True)


class OrderDetailSerializer(OrderSerializer):
    items = OrderItemDetailSerializer(many=True)
    order_timeline = serializers.SerializerMethodField(
        help_text="Order status timeline and history"
    )
    pricing_breakdown = serializers.SerializerMethodField(
        help_text="Detailed pricing breakdown"
    )
    tracking_details = serializers.SerializerMethodField(
        help_text="Tracking and shipping details"
    )
    tracking_number = serializers.SerializerMethodField(
        help_text=(
            "The number the customer can follow the parcel by; empty before "
            "there is one, and when it is of a voucher that was canceled."
        )
    )
    has_invoice = serializers.SerializerMethodField(
        help_text=(
            "True when the order has a retail receipt registered with AADE "
            "(myDATA) and its PDF, so the frontend can show the download "
            "CTA without asking the receipt endpoint. False while the "
            "receipt is pending, rejected or cancelled, and always for a "
            "store that issues its receipts outside the platform."
        )
    )
    has_specimen_receipt = serializers.SerializerMethodField(
        help_text=(
            "True when the storefront may offer the watermarked specimen "
            "receipt (``/order/{id}/specimen/download``): a demo store, "
            "for an order a receipt is issued for (shipped onwards). "
            "Always false on any other store."
        )
    )
    shipment = serializers.SerializerMethodField(
        help_text=(
            "Provider-agnostic shipment payload — frontends can read "
            "this single field instead of branching on boxnow_shipment "
            "/ acs_shipment.  Returns the active provider's detail "
            "serializer dict (shape depends on the provider) or null "
            "when no shipment exists."
        )
    )
    loyalty_points_to_earn = serializers.SerializerMethodField(
        help_text=(
            "Loyalty points this order earns its customer: the points "
            "actually awarded once the order has been credited, the "
            "projection before that. 0 when the program is off, the "
            "order has no account, or it was canceled or refunded."
        )
    )
    shipment_provider_code = serializers.SerializerMethodField(
        help_text=(
            "Identifier of the carrier handling this order — 'acs', "
            "'boxnow', or null when no provider is attached.  Lets "
            "frontends switch on a stable code instead of inspecting "
            "the shipment shape."
        )
    )
    cancellation = serializers.SerializerMethodField(
        help_text=(
            "Cancellation context for CANCELED orders — exposes the "
            "operator-supplied reason, timestamp, and shipment-cancel "
            "outcome from ``order.metadata['cancellation']``. Returns "
            "null when the order was not canceled. Internal flags from "
            "the metadata bag (webhook idempotency markers, mint "
            "tickets) are intentionally not surfaced."
        )
    )
    meta_event_ids = serializers.SerializerMethodField(
        help_text=(
            "Meta Pixel ``eventID`` values the browser must reuse when "
            "firing the matching pixel call on the success page so "
            "Meta dedups the browser event against the server-side "
            "Conversions API event. Only the keys minted at order "
            "creation are surfaced (purchase, initiate_checkout, "
            "add_payment_info). Empty dict when the customer declined "
            "marketing cookies — in that case the browser should not "
            "fire the matching pixel either."
        )
    )
    currency = serializers.SerializerMethodField(
        help_text=(
            "ISO 4217 currency code for every monetary field on the "
            "order (amountDue, shippingPrice, totalPriceItems, …). "
            "Surfaced as a top-level field because djmoney serialises "
            "money fields as bare numbers — without this, the "
            "frontend has no way to know whether ``59.98`` is EUR or "
            "USD, which breaks ad-pixel attribution and cart "
            "totals in multi-currency reports."
        )
    )
    is_first_order = serializers.BooleanField(
        read_only=True,
        help_text=(
            "True when the customer has no earlier non-canceled order: "
            "for an account's order, the account's orders and, once the "
            "account verified its email, the guest orders of that email; "
            "for a guest's, the guest orders of its email. "
            "Feeds the ``new_customer`` parameter of the Google Ads "
            "purchase conversion, which Google asks to be calculated "
            "rather than hardcoded."
        ),
    )
    applied_coupon_codes = serializers.SerializerMethodField(
        help_text=(
            "Coupon codes redeemed on this order (empty when no coupon "
            "was used)."
        )
    )
    phone = PhoneNumberField(read_only=True)
    payment_hold_expires_at = serializers.SerializerMethodField(
        help_text=(
            "When the order's payment link stops being payable: the expiry "
            "the provider applied to the last link opened, or, before any "
            "was opened, the store's hold counted from the order's "
            "creation. Set for every order waiting for an online payment "
            "(PENDING, online pay way, payment not final); null for any "
            "other order."
        )
    )
    payment_decided_by = serializers.SerializerMethodField(
        help_text=(
            "When the store's scheduled unpaid-order sweep, running "
            "normally, will have decided the order: canceled it, and "
            "released its stock, if it is still unpaid. It is the next "
            "sweep run after the payment link expired plus the store's "
            "grace (for a failed payment, also after the failure plus the "
            "store's wait for a retry), plus the longest that run may "
            "take. It moves later if the sweep is paused or a run is cut "
            "short, and is never an instant already past. If the provider "
            "reports the payment as processing during that run, the order "
            "stays open for its outcome. Null when nothing will decide the "
            "order: the sweep does not cancel it (it does not wait for a "
            "payment, the provider is already processing one, or a charge "
            "did not match the total and waits for the store, which "
            "paymentAwaitsReview tells apart), or the sweep is switched off."
        )
    )
    payment_awaits_review = serializers.SerializerMethodField(
        help_text=(
            "True when the provider confirmed a charge that did not match "
            "the order's total and the order is still undecided (PENDING, "
            "payment not final): the money has left the customer, the "
            "order was not marked paid, and the store reconciles it by "
            "hand. Do not offer a new payment link. False for any other "
            "order, including one whose mismatch the store has since "
            "settled, canceled or refunded."
        )
    )
    analytics_purchase = serializers.SerializerMethodField(
        help_text=(
            "GA4 purchase figures (net-of-VAT discounted item prices, unit "
            "discounts, value, tax, shipping and currency), shared with the "
            "server-side Measurement Protocol so the browser tag and server "
            "report the same numbers. Null only when the order's discount "
            "snapshots do not add up."
        )
    )

    @extend_schema_field(AnalyticsPurchaseSerializer(allow_null=True))
    def get_analytics_purchase(self, obj: Order) -> PurchaseFigures | None:
        try:
            return purchase_figures(obj)
        except DiscountSnapshotMismatch:
            logger.error(
                "Order %s has inconsistent discount snapshots; "
                "returning analytics_purchase=null",
                obj.pk,
            )
            return None

    @extend_schema_field(
        {"type": "string", "format": "date-time", "nullable": True}
    )
    def get_payment_hold_expires_at(self, obj: Order) -> str | None:
        if not awaiting_payment(obj):
            return None
        return serializers.DateTimeField().to_representation(hold_ends(obj))

    @extend_schema_field(
        {"type": "string", "format": "date-time", "nullable": True}
    )
    def get_payment_decided_by(self, obj: Order) -> str | None:
        instant = decided_by(obj)
        if instant is None:
            return None
        return serializers.DateTimeField().to_representation(instant)

    def get_payment_awaits_review(self, obj: Order) -> bool:
        return awaits_payment_review(obj)

    @extend_schema_field(
        {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": (
                "Per-event-name UUIDs for Meta Pixel deduplication."
            ),
        }
    )
    def get_meta_event_ids(self, obj: Order) -> dict[str, str]:
        meta = obj.metadata or {}
        meta_ctx = meta.get("meta") or {}
        if not isinstance(meta_ctx, dict):
            return {}
        event_ids = meta_ctx.get("event_ids") or {}
        if not isinstance(event_ids, dict):
            return {}
        return {
            key: str(value)
            for key, value in event_ids.items()
            if isinstance(value, (str, int)) and str(value)
        }

    @extend_schema_field(
        {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Coupon codes redeemed on this order — analytics "
                "attribution (GA4 purchase.coupon) and order detail "
                "display."
            ),
        }
    )
    def get_applied_coupon_codes(self, obj: Order) -> list[str]:
        return [
            redemption.code.code
            for redemption in obj.promotion_redemptions.select_related(
                "code"
            ).all()
            if redemption.code_id
        ]

    @extend_schema_field({"type": "string", "example": "EUR"})
    def get_currency(self, obj: Order) -> str:
        # ``amount_due`` is the canonical reference: it's the field
        # the customer is charged in. Falls back to total_price_items
        # for orders where amount_due is a zero Money (fully covered by
        # deductions), and finally to the project default. Walking
        # multiple sources keeps us safe against the rare case where
        # the order was created with one currency and reconciled in
        # another (shouldn't happen, but cheap to guard against).

        for source_name in (
            "amount_due",
            "total_price_items",
            "shipping_price",
        ):
            money = getattr(obj, source_name, None)
            currency = getattr(money, "currency", None) if money else None
            if currency is not None:
                return str(currency).upper()
        return settings.DEFAULT_CURRENCY

    @extend_schema_field({"type": "boolean"})
    def get_has_invoice(self, obj: Order) -> bool:
        invoice = getattr(obj, "invoice", None)
        return bool(invoice and invoice.is_deliverable())

    @extend_schema_field({"type": "boolean"})
    def get_has_specimen_receipt(self, obj: Order) -> bool:
        return specimen_available(obj)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._shipments: dict[int, dict | None] = {}
        self._parcel_numbers: dict[int, str] = {}

    def serialized_shipment(self, obj: Order) -> dict | None:
        """The carrier shipment payload of ``obj``, computed once per order
        this serializer renders: the generic ``shipment`` field and the
        carrier's own (:class:`CarrierShipmentField`) both read it."""
        if obj.pk not in self._shipments:
            self._shipments[obj.pk] = ShippingService.serialize_shipment(
                obj, context=self.context
            )
        return self._shipments[obj.pk]

    def parcel_number(self, obj: Order) -> str:
        """The number the customer follows, of the same moment as the shipment
        beside it (``order.couriers.loaded_parcel_number``), worked out once per
        order this serializer renders: ``tracking_number`` and
        ``tracking_details`` both give it."""
        if obj.pk not in self._parcel_numbers:
            self._parcel_numbers[obj.pk] = loaded_parcel_number(obj)
        return self._parcel_numbers[obj.pk]

    def get_fields(self):
        """The declared fields, and before the generic ``shipment`` each
        registered carrier's own (``order_shipment_field``, by its
        ``field_rank``): the carriers register after this class is
        defined."""
        carriers = [
            (spec, carrier)
            for carrier in providers_by_field_rank()
            if (spec := carrier.order_shipment_field()) is not None
        ]
        fields = {}
        for name, field in super().get_fields().items():
            if name == "shipment":
                for spec, carrier in carriers:
                    fields[spec.name] = CarrierShipmentField(
                        carrier, spec, self.serialized_shipment
                    )
            fields[name] = field
        return fields

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "additionalProperties": True,
            "description": (
                "Provider-shipment detail payload. Shape varies by "
                "carrier — frontends should read shipmentProviderCode "
                "to decide which fields to render."
            ),
        }
    )
    def get_shipment(self, obj: Order) -> dict | None:
        """Generic provider-agnostic shipment payload.

        Dispatches via ``ShippingService.serialize_shipment(order)``
        which looks up the order's carrier adapter and returns its
        detail-serializer dict.  Frontends migrating off the
        provider-specific fields (``boxnow_shipment`` /
        ``acs_shipment``) should consume this one.
        """
        return self.serialized_shipment(obj)

    @extend_schema_field({"type": "integer"})
    def get_loyalty_points_to_earn(self, obj: Order) -> int:

        return LoyaltyService.get_order_points(obj)

    @extend_schema_field({"type": "string", "nullable": True})
    def get_shipment_provider_code(self, obj: Order) -> str | None:
        provider = getattr(obj, "shipping_provider", None)
        return provider.code if provider is not None else None

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "properties": {
                "reason": {"type": "string"},
                "canceled_at": {"type": "string", "format": "date-time"},
                "previous_status": {"type": "string"},
                "shipment_cancel": {
                    "type": "object",
                    "nullable": True,
                    "properties": {
                        "attempted": {"type": "boolean"},
                        "dispatched": {"type": "boolean"},
                        "error": {"type": "string", "nullable": True},
                    },
                },
            },
        }
    )
    def get_cancellation(self, obj: Order) -> dict | None:
        meta = obj.metadata or {}
        cancellation = meta.get("cancellation")
        if not isinstance(cancellation, dict):
            return None
        out: dict[str, object] = {}
        for key in ("reason", "canceled_at", "previous_status"):
            value = cancellation.get(key)
            if value is not None:
                out[key] = value
        shipment_cancel = cancellation.get("shipment_cancel")
        if isinstance(shipment_cancel, dict):
            out["shipment_cancel"] = {
                "attempted": bool(shipment_cancel.get("attempted")),
                "dispatched": bool(shipment_cancel.get("dispatched")),
                "error": shipment_cancel.get("error"),
            }
        return out or None

    # OrderHistory is the full audit trail (visible in Django admin);
    # the customer-facing timeline is a curated subset of state
    # transitions that actually matter to the buyer. Operational
    # NOTE rows ("email sent", "item added", "Order created")
    # belong in the admin log only — surfacing them as customer
    # timeline entries duplicates information already in the order
    # body and leaks internal addresses (e.g. confirmation email
    # recipients).
    CUSTOMER_VISIBLE_HISTORY_TYPES: ClassVar[frozenset[str]] = frozenset(
        {"STATUS", "PAYMENT", "SHIPPING", "REFUND"}
    )

    @extend_schema_field(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "change_type": {"type": "string"},
                    "timestamp": {"type": "string"},
                    "description": {"type": "string"},
                    "user": {"type": "string", "nullable": True},
                    "previous_value": {"type": "object", "nullable": True},
                    "new_value": {"type": "object", "nullable": True},
                },
            },
        }
    )
    def get_order_timeline(self, obj):
        # The synthetic CREATED entry carries no description: the
        # storefront localises the title via ``timeline.title.created``
        # and the row reads cleanly as just the title + timestamp.
        timeline = [
            {
                "change_type": "CREATED",
                "timestamp": obj.created_at,
                "description": "",
                "user": None,
                "previous_value": None,
                "new_value": None,
            }
        ]

        # Uses prefetched data from for_detail() — no extra query
        for history in obj.history.all():
            if history.change_type not in self.CUSTOMER_VISIBLE_HISTORY_TYPES:
                continue
            timeline.append(
                {
                    "change_type": history.change_type,
                    "timestamp": history.created_at,
                    "description": self._describe_history_entry(history),
                    "user": history.user.full_name if history.user else None,
                    "previous_value": self._sanitize_history_value(
                        history.previous_value
                    ),
                    "new_value": self._sanitize_history_value(
                        history.new_value
                    ),
                }
            )

        return timeline

    # Internal provider tokens that must never reach the customer-facing
    # timeline. PAYMENT history rows store the raw Stripe PaymentIntent id
    # / Viva transaction id in ``new_value`` — useful for ops, but an
    # internal reference the order owner has no business seeing.
    _HISTORY_VALUE_BLOCKLIST = frozenset({"payment_id"})

    @classmethod
    def _sanitize_history_value(cls, value):
        if not isinstance(value, dict):
            return value
        return {
            k: v
            for k, v in value.items()
            if k not in cls._HISTORY_VALUE_BLOCKLIST
        }

    @staticmethod
    def _status_label(choices, value) -> str:
        """The translated label of a stored status code.

        History stores the enum value; payment rows written before the
        values were made uniform hold it lowercased. An unknown value
        is shown as stored rather than dropped.
        """
        try:
            return str(choices(str(value).upper()).label)
        except ValueError:
            return str(value)

    @classmethod
    def _describe_history_entry(cls, history) -> str:
        """Render a customer-readable description for an OrderHistory row.

        ``OrderHistory.log_*`` helpers store a short generic
        ``description`` ("Payment information updated") and put the
        real content in ``new_value`` / ``previous_value``. This
        helper unwraps the JSON payload so the customer sees the
        actual transition instead of the generic sentinel.
        """
        change_type = history.change_type
        new_value = history.new_value or {}
        previous_value = history.previous_value or {}

        if change_type == "STATUS":
            prev = (
                previous_value.get("status")
                if isinstance(previous_value, dict)
                else None
            )
            new = (
                new_value.get("status") if isinstance(new_value, dict) else None
            )
            if prev and new:
                return (
                    f"{cls._status_label(OrderStatus, prev)} → "
                    f"{cls._status_label(OrderStatus, new)}"
                )
            return history.description

        if change_type == "PAYMENT":
            # ``previous_value`` may carry ``payment_status``; new
            # may carry ``payment_status`` + ``provider`` +
            # ``payment_id``. Surface the status transition + the
            # provider (no payment_id — that's an internal token).
            if isinstance(new_value, dict):
                new_status = new_value.get("payment_status")
                provider = new_value.get("provider")
                prev_status = (
                    previous_value.get("payment_status")
                    if isinstance(previous_value, dict)
                    else None
                )
                parts = []
                if prev_status and new_status:
                    parts.append(
                        f"{cls._status_label(PaymentStatus, prev_status)} → "
                        f"{cls._status_label(PaymentStatus, new_status)}"
                    )
                elif new_status:
                    parts.append(cls._status_label(PaymentStatus, new_status))
                if provider:
                    parts.append(f"({provider})")
                if parts:
                    return " ".join(parts)
            return history.description

        if change_type == "REFUND":
            # ``log_refund`` already builds a useful description
            # from ``refund_data``; keep it but trim noise.
            return history.description

        # SHIPPING / CUSTOMER / ITEMS / ADDRESS / OTHER — fall back
        # to the generic stored description until we have a richer
        # log helper for them.
        return history.description

    @extend_schema_field(
        {
            "type": "object",
            "properties": {
                "items_subtotal": {"type": "number"},
                "shipping_cost": {"type": "number"},
                "payment_method_fee": {"type": "number"},
                "extras_total": {"type": "number"},
                "discount": {"type": "number"},
                "loyalty_discount": {"type": "number"},
                "gift_card_amount": {"type": "number"},
                "grand_total": {"type": "number"},
                "currency": {"type": "string"},
                "amount_due": {"type": "number"},
                "remaining_amount": {"type": "number"},
                "vat_total": {"type": "number"},
            },
        }
    )
    def get_pricing_breakdown(self, obj) -> dict:
        items_total = (
            obj.total_price_items.amount if obj.total_price_items else 0
        )
        shipping_total = obj.shipping_price.amount if obj.shipping_price else 0
        payment_fee = (
            obj.payment_method_fee.amount if obj.payment_method_fee else 0
        )
        extras_total = (
            obj.total_price_extra.amount if obj.total_price_extra else 0
        )
        discount = obj.discount_amount.amount if obj.discount_amount else 0
        loyalty = obj.loyalty_discount.amount if obj.loyalty_discount else 0
        gift_card = obj.gift_card_amount.amount if obj.gift_card_amount else 0

        # ``Order.grand_total`` is what the order totals to, discounts
        # taken off; ``amount_due`` is what the customer owes after the
        # gift-card portion too, and ``remaining_amount`` what of that is
        # still to be paid (the whole of it until the payment settles).
        # The Go gateway relays this payload to AI agents.
        grand_total = obj.grand_total.amount

        return {
            "items_subtotal": items_total,
            "shipping_cost": shipping_total,
            "payment_method_fee": payment_fee,
            "extras_total": extras_total,
            "discount": discount,
            "loyalty_discount": loyalty,
            "gift_card_amount": gift_card,
            "grand_total": grand_total,
            "currency": obj.total_price_items.currency.code,
            "amount_due": obj.amount_due.amount,
            "remaining_amount": obj.remaining_amount.amount,
            # The VAT the order charged (``Order.vat_total``), for the
            # storefront's GA4 ``purchase`` ``tax``.
            "vat_total": obj.vat_total.amount,
        }

    @extend_schema_field(
        {
            "type": "object",
            "nullable": True,
            "properties": {
                "tracking_number": {
                    "type": "string",
                    "nullable": True,
                },
                "shipping_carrier": {
                    "type": "string",
                    "nullable": True,
                },
                "has_tracking": {"type": "boolean"},
                "estimated_delivery": {
                    "type": "string",
                    "format": "date",
                    "nullable": True,
                },
                "tracking_url": {
                    "type": "string",
                    "nullable": True,
                },
            },
        }
    )
    def get_tracking_details(self, obj) -> dict | None:
        number = self.parcel_number(obj)
        return {
            "tracking_number": number,
            "shipping_carrier": obj.shipping_carrier,
            "has_tracking": bool(number),
            "estimated_delivery": (
                obj.estimated_delivery.isoformat()
                if obj.estimated_delivery
                else None
            ),
            "tracking_url": tracking_url(obj.shipping_carrier, number),
        }

    @extend_schema_field(
        {
            "type": "string",
            "maxLength": Order.tracking_number.field.max_length,
        }
    )
    def get_tracking_number(self, obj: Order) -> str:
        return self.parcel_number(obj)

    class Meta(OrderSerializer.Meta):
        fields = (
            *OrderSerializer.Meta.fields,
            "items",
            "country",
            "region",
            "pay_way",
            "order_timeline",
            "pricing_breakdown",
            "tracking_details",
            "has_invoice",
            "has_specimen_receipt",
            "shipment",
            "shipment_provider_code",
            "loyalty_points_to_earn",
            "cancellation",
            "applied_coupon_codes",
            "phone",
            "document_type",
            "payment_id",
            "payment_status",
            "payment_method",
            "tracking_number",
            "shipping_carrier",
            "customer_full_name",
            "is_completed",
            "is_canceled",
            "full_address",
            "meta_event_ids",
            "currency",
            "is_first_order",
            "payment_hold_expires_at",
            "payment_decided_by",
            "payment_awaits_review",
            "agent_checkout",
            "analytics_purchase",
        )
        read_only_fields = (
            *OrderSerializer.Meta.read_only_fields,
            "order_timeline",
            "pricing_breakdown",
            "tracking_details",
            "has_invoice",
            "has_specimen_receipt",
            "shipment",
            "shipment_provider_code",
            "loyalty_points_to_earn",
            "payment_hold_expires_at",
            "payment_decided_by",
            "payment_awaits_review",
            "agent_checkout",
            "analytics_purchase",
        )


class OrderTrackingSerializer(OrderDetailSerializer):
    """An order as ``POST /order/lookup`` answers it: where the order
    stands, what it holds and its tracking.

    Nothing that reads or acts on the customer: no address, phone or
    name, and no uuid, which opens the guest's pay and cancel routes.
    """

    items = OrderTrackingItemSerializer(many=True, read_only=True)

    class Meta(OrderDetailSerializer.Meta):
        fields = (
            "id",
            "status",
            "status_display",
            "payment_status",
            "payment_status_display",
            "is_paid",
            "created_at",
            "items",
            "pricing_breakdown",
            "tracking_details",
        )
        read_only_fields = fields
