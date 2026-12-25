from __future__ import annotations

import logging

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Sum
from django.utils.translation import gettext_lazy as _
from djmoney.money import Money
from drf_spectacular.utils import extend_schema_view
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from cart.services import replaceable_orders
from cart.views.cart_schema import CART_TOKEN_HEADERS
from core.api.action_config import (
    ActionConfig,
    SerializersConfig,
    create_schema_view_config,
)
from core.api.serializers import ErrorResponseSerializer
from core.api.throttling import AnonIpRateThrottle, UserBudgetThrottle
from core.api.views import BaseModelViewSet
from core.utils.i18n import active_language_code
from giftcard.enum import GiftCardPurchaseStatus
from giftcard.models import (
    GiftCard,
    GiftCardPurchase,
    GiftCardWithdrawal,
)
from giftcard.providers import DEFAULT_GIFT_CARD_PROVIDER
from giftcard.serializers import (
    GiftCardCheckRequestSerializer,
    GiftCardCheckResponseSerializer,
    GiftCardErrorResponseSerializer,
    GiftCardPurchaseRequestSerializer,
    GiftCardPurchaseResponseSerializer,
    GiftCardPurchaseStatusResponseSerializer,
    GiftCardSerializer,
    GiftCardWithdrawalCreateSerializer,
    GiftCardWithdrawalLookupSerializer,
    GiftCardWithdrawalOfferSerializer,
    GiftCardWithdrawalSerializer,
)
from giftcard.services import GiftCardError, GiftCardService
from giftcard.throttles import GiftCardCheckThrottle
from giftcard.withdrawals import (
    GiftCardWithdrawalNotAvailable,
    GiftCardWithdrawalService,
)
from order.checkout.legal_acceptance import (
    LegalDocumentChangedError,
    OrderLegalAcceptanceService,
)
from order.checkout.legal_refusal import legal_document_refusal
from order.payments import payment
from order.payments.payment_binding import PaymentPurpose
from order.serializers.order_create import OrderCreateErrorSerializer
from order.throttles import (
    OrderLookupThrottle,
    PaymentAttemptAnonThrottle,
    PaymentAttemptThrottle,
)
from page_config.models import LegalDocumentUnavailableError
from pay_way.services import PayWayService
from tenant.permissions import (
    IsCatalogueEnabled,
    IsGiftCardsEnabled,
    IsGiftCardsRuntimeEnabled,
)

logger = logging.getLogger(__name__)

serializers_config: SerializersConfig = {
    "check": ActionConfig(
        request=GiftCardCheckRequestSerializer,
        response=GiftCardCheckResponseSerializer,
        responses={400: GiftCardErrorResponseSerializer},
        operation_id="checkGiftCard",
        summary=_("Check a gift card's balance"),
        description=_(
            "What the card can pay at checkout. When the request names its "
            "cart, as every cart endpoint finds it (the X-Cart-Id header or "
            "the signed-in shopper), what that cart's own unpaid orders hold "
            "of the card is included, because its next order replaces them. "
            "Without a cart, the card's balance."
        ),
        parameters=CART_TOKEN_HEADERS,
        tags=["Gift Cards"],
    ),
    "purchase": ActionConfig(
        request=GiftCardPurchaseRequestSerializer,
        response=GiftCardPurchaseResponseSerializer,
        responses={
            400: GiftCardErrorResponseSerializer,
            409: OrderCreateErrorSerializer,
        },
        operation_id="purchaseGiftCard",
        summary=_("Buy a gift card (online payment)"),
        tags=["Gift Cards"],
    ),
    "mine": ActionConfig(
        response=GiftCardSerializer,
        many=True,
        operation_id="listMyGiftCards",
        summary=_("List the gift cards linked to my account"),
        tags=["Gift Cards"],
    ),
    "mine_all": ActionConfig(
        response=GiftCardSerializer,
        many=True,
        paginated=False,
        operation_id="listAllMyGiftCards",
        summary=_("Every gift card linked to my account, in one list"),
        tags=["Gift Cards"],
    ),
    "purchase_status": ActionConfig(
        response=GiftCardPurchaseStatusResponseSerializer,
        operation_id="getGiftCardPurchaseStatus",
        summary=_("Poll a gift card purchase's payment status"),
        tags=["Gift Cards"],
    ),
}


# The account summary shows every card a customer holds: a short list,
# their own, read in full.
UNPAGINATED_ACTIONS = frozenset({"mine"})


@extend_schema_view(
    **create_schema_view_config(
        model_class=GiftCard,
        display_config={"tag": "Gift Cards"},
        serializers_config=serializers_config,
        error_serializer=ErrorResponseSerializer,
        unpaginated_actions=UNPAGINATED_ACTIONS,
    )
)
class GiftCardViewSet(BaseModelViewSet):
    """Shopper-facing gift-card endpoints.

    Balance check + purchase are guest-capable (gated by the tenant's
    gift-cards plan flag and the merchant's runtime switch, both with
    404 semantics); redemption itself happens at order creation via
    ``gift_card_codes``.
    """

    queryset = GiftCard.objects.none()
    serializers_config = serializers_config
    unpaginated_actions = UNPAGINATED_ACTIONS

    def get_permissions(self):
        # A purchase's status keeps answering after either switch goes
        # off: the shopper polling it has already paid, and the card is
        # issued. A store that never sold cards has no purchase to find.
        if self.action == "purchase_status":
            self.permission_classes = [AllowAny]
        else:
            caller = (
                IsAuthenticated
                if self.action in ("mine", "mine_all")
                else AllowAny
            )
            self.permission_classes = [
                IsCatalogueEnabled,
                IsGiftCardsEnabled,
                IsGiftCardsRuntimeEnabled,
                caller,
            ]
        return super().get_permissions()

    def get_throttles(self):
        if self.action == "purchase_status":
            # Same tight budget as the balance oracle — the poll leaks
            # nothing but must not be a free enumeration channel.
            return [
                GiftCardCheckThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        if self.action == "check":
            # Balance check is a bearer-code oracle — budget it tightly.
            return [
                GiftCardCheckThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        if self.action == "purchase":
            return [
                PaymentAttemptThrottle(),
                PaymentAttemptAnonThrottle(),
                AnonIpRateThrottle(),
                UserBudgetThrottle(),
            ]
        return super().get_throttles()

    @action(detail=False, methods=["POST"])
    def check(self, request):
        """POST /api/v1/giftcard/check — balance + redeemability.

        What checkout can spend: the cart the request addresses gets back
        what its own unpaid orders hold, since its next checkout replaces
        them (``cart.services.replaceable_orders``). Without a cart, the
        ledger's balance."""
        request_serializer_class = self.get_request_serializer()
        serializer = request_serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            card = GiftCardService.check(serializer.validated_data["code"])
        except GiftCardError as exc:
            return Response(
                {
                    "detail": exc.message,
                    "reason": exc.reason,
                    "code": exc.reason,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        balance = card.balance_without(replaceable_orders(request).ids)
        refusal = GiftCardService.refusal(card, balance)
        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            {
                "code": card.code,
                "balance": balance.amount,
                "currency": str(balance.currency),
                "expires_at": card.expires_at,
                "is_redeemable": refusal is None,
            }
            | (
                {}
                if refusal is None
                else {"reason": refusal.reason, "detail": refusal.message}
            )
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["POST"])
    def purchase(self, request):
        """POST /api/v1/giftcard/purchase — start an online payment.

        Two provider flows, matching the store's checkout providers:
        stripe = inline PaymentIntent (clientSecret in the response,
        completed by ``handle_stripe_payment_succeeded``); viva_wallet
        = hosted Smart Checkout redirect (checkoutUrl in the response,
        completed by the Viva webhook's gift-card branch). Offline
        payment makes no sense for an email-delivered voucher.
        """

        if not GiftCardService.is_enabled():
            return Response(
                {
                    "detail": _("Gift cards are not available."),
                    "reason": "gift_card_invalid",
                    "code": "gift_card_invalid",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        request_serializer_class = self.get_request_serializer()
        serializer = request_serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        provider_code = (
            data.get("payment_provider") or DEFAULT_GIFT_CARD_PROVIDER
        )

        user = request.user if request.user.is_authenticated else None
        buyer_email = data.get("buyer_email") or (user.email if user else "")
        if not buyer_email:
            return Response(
                {
                    "detail": _("Buyer email is required."),
                    "reason": "gift_card_buyer_email_required",
                    "code": "gift_card_buyer_email_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            GiftCardService.validate_purchase_amount(data["amount"])
            GiftCardService.validate_delivery_date(
                data.get("deliver_at"), GiftCardService.default_expiry()
            )
        except GiftCardError as exc:
            return Response(
                {
                    "detail": exc.message,
                    "reason": exc.reason,
                    "code": exc.reason,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not PayWayService.is_provider_configured(provider_code):
            return Response(
                {
                    "detail": _(
                        "Gift card purchase is not available for this store."
                    ),
                    "reason": "gift_card_purchase_unavailable",
                    "code": "gift_card_purchase_unavailable",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        terms = None
        if "legal_documents" in data:
            try:
                terms = OrderLegalAcceptanceService.accept(
                    request, shown=data["legal_documents"]
                ).terms
            except (
                LegalDocumentChangedError,
                LegalDocumentUnavailableError,
            ) as error:
                return legal_document_refusal(error)

        amount = Money(data["amount"], GiftCardService.default_currency())
        purchase = GiftCardPurchase.objects.create(
            buyer=user,
            buyer_email=buyer_email,
            amount=amount,
            recipient_email=data["recipient_email"],
            recipient_name=data.get("recipient_name", ""),
            sender_name=data.get("sender_name", ""),
            message=data.get("message", ""),
            deliver_at=data.get("deliver_at"),
            provider_code=provider_code,
            language_code=active_language_code(),
            terms_version=terms,
        )

        provider = payment.get_payment_provider(provider_code)
        response_payload = {
            "purchase_uuid": purchase.uuid,
            "provider": provider_code,
            "amount": amount.amount,
            "currency": str(amount.currency),
        }

        # Hosted-redirect providers mint a checkout session; one that
        # mints a client-confirmed intent returns a client secret the
        # browser confirms. Asking the
        # capability rather than the vendor name means a new PSP picks
        # the right branch by declaring what it does.
        if not payment.provider_supports(
            provider_code, "supports_payment_intent"
        ):
            # Hosted redirect: mint a Smart Checkout order. Its
            # orderCode is stored as payment_id — that is how BOTH the
            # webhook's gift-card branch and the viva_return resolver
            # find the purchase again.
            success, payment_data = provider.create_checkout_session(
                amount=amount,
                order_id=f"giftcard-{purchase.pk}",
                order_uuid=f"giftcard:{purchase.uuid}",
                description=str(_("Gift card {amount}").format(amount=amount)),
                customer_email=buyer_email,
            )
            if success:
                purchase.payment_id = str(payment_data["session_id"])
                purchase.save(update_fields=["payment_id"])
                response_payload["checkout_url"] = payment_data["checkout_url"]
        else:
            success, payment_data = provider.process_payment(
                amount=amount,
                order_id=f"giftcard_{purchase.uuid}",
                order_uuid=f"giftcard_{purchase.uuid}",
                customer_email=buyer_email,
                purpose=PaymentPurpose.GIFT_CARD,
                subject=str(purchase.uuid),
            )
            if success:
                purchase.payment_id = payment_data["payment_id"]
                purchase.save(update_fields=["payment_id"])
                response_payload["client_secret"] = payment_data[
                    "client_secret"
                ]
                response_payload["payment_intent_id"] = payment_data[
                    "payment_id"
                ]

        if not success:
            purchase.status = GiftCardPurchaseStatus.FAILED
            purchase.save(update_fields=["status"])
            logger.error(
                "Gift card purchase payment start failed (%s): %s",
                provider_code,
                payment_data.get("error"),
            )
            return Response(
                {
                    "detail": _("Failed to start the payment."),
                    "reason": "gift_card_payment_failed",
                    "code": "gift_card_payment_failed",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(response_payload)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["GET"], url_path="purchase-status")
    def purchase_status(self, request):
        """GET /api/v1/giftcard/purchase-status?uuid= — poll a purchase.

        The Viva redirect races the webhook, so the storefront return
        page polls this until the purchase flips PAID/FAILED. The UUID
        is unguessable — same access model as guest orders.
        """
        purchase_uuid = (request.query_params.get("uuid") or "").strip()
        if not purchase_uuid:
            return Response(
                {"detail": _("Missing uuid."), "code": "uuid_required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            purchase = GiftCardPurchase.objects.get(uuid=purchase_uuid)
        except (
            GiftCardPurchase.DoesNotExist,
            DjangoValidationError,
            ValueError,
        ):
            return Response(
                {
                    "detail": _("Purchase not found."),
                    "code": "purchase_not_found",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        response_serializer_class = self.get_response_serializer()
        response_serializer = response_serializer_class(
            {"purchase_uuid": purchase.uuid, "status": purchase.status}
        )
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["GET"])
    def mine(self, request):
        """GET /api/v1/giftcard/mine — cards linked to my account.

        Paginated envelope — the generated OpenAPI contract wraps
        ``many=True`` list actions in the standard paginator shape
        (loyalty transactions precedent).
        """
        response_serializer_class = self.get_response_serializer()
        return self.paginate_and_serialize(
            self._my_cards(request),
            request,
            serializer_class=response_serializer_class,
        )

    @action(
        detail=False, methods=["GET"], pagination_class=None, filter_backends=[]
    )
    def mine_all(self, request):
        """GET /api/v1/giftcard/mine/all: every card linked to my account,
        newest first, in one array, for the account summary (a short list,
        the customer's own)."""
        serializer = self.get_response_serializer()(
            self._my_cards(request),
            many=True,
            context=self.get_serializer_context(),
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @staticmethod
    def _my_cards(request):
        """The account's cards, each balance summed in the one query
        (``ledger_total``, which ``GiftCard.balance`` reads) rather than one
        SUM per card."""
        return (
            GiftCard.objects.filter(issued_to=request.user)
            .select_related("purchase")
            .annotate(ledger_total=Sum("transactions__amount"))
            .prefetch_related("transactions")
            .order_by("-created_at")
        )


withdrawal_serializers_config: SerializersConfig = {
    "lookup": ActionConfig(
        request=GiftCardWithdrawalLookupSerializer,
        response=GiftCardWithdrawalOfferSerializer,
        responses={404: ErrorResponseSerializer},
        operation_id="lookupGiftCardWithdrawal",
        summary=_("What a gift card purchase can be withdrawn from"),
        description=_(
            "The last day to withdraw from a gift card purchase and what "
            "would be refunded, opened by its number and the buyer's email, "
            "or by its signed-in buyer. Everything that opens nothing answers "
            "the same 404."
        ),
        tags=["Gift Cards"],
    ),
    "create": ActionConfig(
        request=GiftCardWithdrawalCreateSerializer,
        responses={
            201: GiftCardWithdrawalSerializer,
            404: ErrorResponseSerializer,
        },
        operation_id="createGiftCardWithdrawal",
        summary=_("Withdraw from a gift card purchase"),
        description=_(
            "Send a withdrawal statement for a gift card purchase. The card "
            "is blocked at once and the buyer is emailed an acknowledgement."
        ),
        tags=["Gift Cards"],
    ),
}


def _withdrawal_not_available() -> NotFound:
    return NotFound(
        _("No gift card purchase with these details can be withdrawn from."),
        code="withdrawal_not_available",
    )


@extend_schema_view(
    **create_schema_view_config(
        model_class=GiftCardWithdrawal,
        display_config={"tag": "Gift Cards"},
        serializers_config=withdrawal_serializers_config,
        error_serializer=ErrorResponseSerializer,
        include_language_param=False,
        include_pagination_params=False,
    ),
)
class GiftCardWithdrawalViewSet(BaseModelViewSet):
    """The withdrawal function for a gift card purchase
    (``giftcard.withdrawals``). Behind no feature switch: the right does not
    depend on whether the store still sells cards."""

    queryset = GiftCardWithdrawal.objects.none()
    serializers_config = withdrawal_serializers_config
    permission_classes = [AllowAny]
    pagination_class = None
    filter_backends = []

    def get_throttles(self):
        # A number and an email that open a purchase say this person bought
        # here: the order lookup's own budget.
        return [OrderLookupThrottle(), *super().get_throttles()]

    def _purchase(self, data):
        user = self.request.user
        if "email" in data:
            purchase = GiftCardWithdrawalService.find_by_email(
                data["purchase_id"], data["email"]
            )
        else:
            purchase = GiftCardWithdrawalService.find_owned(
                data["purchase_id"], user
            )
        if purchase is None:
            raise _withdrawal_not_available()
        return purchase

    def _validated(self, request):
        serializer = self.get_request_serializer()(
            data=request.data,
            context={"is_authenticated": request.user.is_authenticated},
        )
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    @action(detail=False, methods=["POST"])
    def lookup(self, request, *args, **kwargs):
        offer = GiftCardWithdrawalService.offer(
            self._purchase(self._validated(request))
        )
        if offer is None:
            raise _withdrawal_not_available()
        return Response(self.get_response_serializer()(offer).data)

    def create(self, request, *args, **kwargs):
        data = self._validated(request)
        try:
            withdrawal = GiftCardWithdrawalService.submit(
                self._purchase(data),
                key=data["key"],
                full_name=data["full_name"],
                reason=data["reason"],
            )
        except GiftCardWithdrawalNotAvailable as error:
            raise _withdrawal_not_available() from error
        return Response(
            GiftCardWithdrawalSerializer(withdrawal).data,
            status=status.HTTP_201_CREATED,
        )
