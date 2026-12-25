from django.utils.translation import gettext_lazy as _
from djmoney.contrib.django_rest_framework import MoneyField
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from giftcard.models import (
    GiftCard,
    GiftCardTransaction,
    GiftCardWithdrawal,
)
from giftcard.providers import DEFAULT_GIFT_CARD_PROVIDER
from order.models.withdrawal import WITHDRAWAL_REASON_MAX_LENGTH
from order.payments.payment import registered_provider_codes
from order.serializers.shown_legal_documents import (
    ShownLegalDocumentSerializer,
    ShownLegalDocumentsSerializer,
)


class GiftCardCheckRequestSerializer(serializers.Serializer):
    code = serializers.CharField(
        max_length=32,
        help_text=_("Gift card code (case-insensitive)"),
    )


class GiftCardCheckResponseSerializer(serializers.Serializer):
    code = serializers.CharField()
    balance = serializers.DecimalField(max_digits=11, decimal_places=2)
    currency = serializers.CharField(max_length=3)
    expires_at = serializers.DateTimeField(allow_null=True)
    is_redeemable = serializers.BooleanField()
    reason = serializers.CharField(
        required=False,
        help_text=_(
            "Why the card cannot pay, only when isRedeemable is false: "
            "gift_card_on_hold (the payment that bought it is in dispute; "
            "the balance is kept) or gift_card_not_redeemable. The checkout "
            "refuses the card with the same value."
        ),
    )
    detail = serializers.CharField(
        required=False,
        help_text=_("The reason as a sentence to show the shopper."),
    )


class GiftCardErrorResponseSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text=_("Human-readable message"))
    reason = serializers.CharField(
        help_text=_("Machine-readable reason, e.g. gift_card_invalid")
    )
    code = serializers.CharField(
        required=False, help_text=_("The same value as ``reason``.")
    )


class GiftCardPurchaseRequestSerializer(ShownLegalDocumentsSerializer):
    """A gift card to buy, and the legal texts its buyer was shown."""

    # Optional until the storefront that sends it is live, then required
    # (#1336): a purchase that names no text records none
    # (docs/order/withdrawal.md §7.6).
    legal_documents = ShownLegalDocumentSerializer(
        many=True,
        write_only=True,
        required=False,
        help_text=_(
            "The version of each of the terms of use and the privacy "
            "policy the buyer was shown, each named once. A version that "
            "is no longer the one in force refuses the purchase with 409 "
            "legal_document_changed. The purchase records the terms."
        ),
    )
    amount = serializers.DecimalField(
        max_digits=11,
        decimal_places=2,
        min_value=0,
        help_text=_(
            "Card value in EUR — bounded by GIFT_CARD_MIN_AMOUNT / "
            "GIFT_CARD_MAX_AMOUNT"
        ),
    )
    buyer_email = serializers.EmailField(
        required=False,
        allow_blank=True,
        help_text=_(
            "Required for guests; authenticated buyers default to "
            "their account email"
        ),
    )
    recipient_email = serializers.EmailField()
    recipient_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    sender_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    message = serializers.CharField(
        max_length=2000, required=False, allow_blank=True, default=""
    )
    deliver_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=_("Empty means deliver right after payment"),
    )
    # Choices come from the payment registry, not a literal pair kept
    # in step by hand. A third PSP is registered once and appears here.
    payment_provider = serializers.ChoiceField(
        choices=[(code, code) for code in sorted(registered_provider_codes())],
        default=DEFAULT_GIFT_CARD_PROVIDER,
        help_text=_(
            "stripe = inline card element (clientSecret in the "
            "response); viva_wallet = hosted Smart Checkout redirect "
            "(checkoutUrl in the response). Only providers the store "
            "has credentials for are accepted."
        ),
    )


class GiftCardPurchaseResponseSerializer(serializers.Serializer):
    purchase_uuid = serializers.UUIDField()
    provider = serializers.CharField(
        help_text=_("Which provider flow the client must run")
    )
    client_secret = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_("Stripe PaymentIntent client secret (stripe only)"),
    )
    payment_intent_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_("Stripe PaymentIntent id (stripe only)"),
    )
    checkout_url = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_(
            "Viva Smart Checkout URL to redirect the buyer to "
            "(viva_wallet only)"
        ),
    )
    amount = serializers.DecimalField(max_digits=11, decimal_places=2)
    currency = serializers.CharField(max_length=3)


class GiftCardPurchaseStatusResponseSerializer(serializers.Serializer):
    """Polled by the storefront return page while the provider webhook
    races the browser redirect."""

    purchase_uuid = serializers.UUIDField()
    status = serializers.CharField(
        help_text=_("PENDING / PAID / FAILED / CANCELED")
    )


class GiftCardTransactionSerializer(
    serializers.ModelSerializer[GiftCardTransaction]
):
    class Meta:
        model = GiftCardTransaction
        fields = ("id", "kind", "amount", "order", "created_at")
        read_only_fields = fields


class GiftCardSerializer(serializers.ModelSerializer[GiftCard]):
    initial_value = MoneyField(max_digits=11, decimal_places=2, read_only=True)
    balance = serializers.SerializerMethodField()
    transactions = GiftCardTransactionSerializer(many=True, read_only=True)
    # Override the ModelSerializer default for ``recipient_email``: the
    # column is ``EmailField(blank=True, default="")``, and a card issued
    # with no recipient (in the admin, to an account) stores "". A
    # read-only model field loses ``allow_blank``, so the OpenAPI contract
    # declared a plain email, and Zod 4's ``z.email()`` rejects "": the
    # shopper's whole card list was refused mid-parse even though Django
    # answered 200. Declared ``allow_null=True`` it reads ``string | null``,
    # and ``to_representation`` surfaces "" as ``null``.
    recipient_email = serializers.EmailField(read_only=True, allow_null=True)

    on_hold = serializers.BooleanField(
        source="is_on_hold",
        required=False,
        help_text=_(
            "The payment that bought the card is in dispute, so the card "
            "cannot pay until the dispute is won. Its balance is kept."
        ),
    )

    @extend_schema_field(
        serializers.DecimalField(max_digits=11, decimal_places=2)
    )
    def get_balance(self, obj: GiftCard):
        return obj.balance.amount

    def to_representation(self, instance):
        """The column stores "" for a card with no recipient, but on the
        wire that is ``null``, as its ``nullable: true`` declares."""
        data = super().to_representation(instance)
        if data.get("recipient_email") == "":
            data["recipient_email"] = None
        return data

    class Meta:
        model = GiftCard
        fields = (
            "id",
            "uuid",
            "code",
            "initial_value",
            "balance",
            "status",
            "on_hold",
            "expires_at",
            "recipient_email",
            "recipient_name",
            "sender_name",
            "message",
            "delivered_at",
            "transactions",
            "created_at",
        )
        read_only_fields = fields


class GiftCardWithdrawalLookupSerializer(serializers.Serializer):
    purchase_id = serializers.IntegerField(
        min_value=1,
        help_text=_("The gift card purchase number on the receipt."),
    )
    email = serializers.EmailField(
        required=False,
        max_length=255,
        help_text=_(
            "The buyer's email. Required unless the purchase's signed-in "
            "buyer asks."
        ),
    )

    def validate(self, attrs):
        if "email" not in attrs and not self.context["is_authenticated"]:
            raise serializers.ValidationError(
                {"email": _("Give the email the gift card was bought with.")},
                code="required",
            )
        return attrs


class GiftCardWithdrawalOfferSerializer(serializers.Serializer):
    """What a gift card purchase can still be withdrawn from
    (``giftcard.withdrawals.Offer``)."""

    deadline = serializers.DateField(
        help_text=_("The last day a statement can be sent.")
    )
    amount = serializers.DecimalField(
        source="purchase.amount.amount", max_digits=11, decimal_places=2
    )
    refund_amount = serializers.DecimalField(
        source="refund",
        max_digits=11,
        decimal_places=2,
        help_text=_("What would be refunded: the value not used."),
    )
    currency = serializers.CharField(
        source="purchase.amount.currency.code", max_length=3
    )


class GiftCardWithdrawalCreateSerializer(GiftCardWithdrawalLookupSerializer):
    key = serializers.UUIDField(
        help_text=_(
            "A key the client makes once for this statement. Sending the "
            "same key again returns the statement it first recorded."
        ),
    )
    full_name = serializers.CharField(max_length=255)
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=WITHDRAWAL_REASON_MAX_LENGTH,
        help_text=_("Optional: a reason is never required."),
    )


class GiftCardWithdrawalSerializer(serializers.ModelSerializer):
    """A statement as its sender reads it: no staff note."""

    purchase_id = serializers.IntegerField(read_only=True)
    status_display = serializers.CharField(
        source="get_status_display", read_only=True
    )
    refund_amount = serializers.DecimalField(
        source="owed_at_submit",
        max_digits=11,
        decimal_places=2,
        read_only=True,
        help_text=_("What was to be refunded when the statement was sent."),
    )
    currency = serializers.CharField(
        source="purchase.amount.currency.code", read_only=True
    )

    class Meta:
        model = GiftCardWithdrawal
        fields = (
            "id",
            "purchase_id",
            "full_name",
            "email",
            "reason",
            "status",
            "status_display",
            "submitted_at",
            "refund_amount",
            "currency",
        )
        read_only_fields = fields
