from __future__ import annotations

from allauth.idp.oidc.contrib.rest_framework.authentication import (
    TokenAuthentication,
)
from allauth.idp.oidc.contrib.rest_framework.permissions import (
    TokenPermission,
)
from allauth.idp.oidc.internal.oauthlib.server import get_server
from allauth.idp.oidc.internal.oauthlib.utils import (
    extract_params,
    get_validator_context,
)
from allauth.idp.oidc.internal.resources import is_resources_subset
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import AuthenticationFailed, NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from agent.oidc import (
    SCOPE_FAVOURITES_READ,
    SCOPE_LOYALTY_READ,
    SCOPE_ORDERS_READ,
    store_mcp_resource,
)
from agent.serializers import AgentFavouriteSerializer, AgentProfileSerializer
from builder import brand_guide
from builder.models import BrandGuide
from builder.serializers import ChatBrandGuideSerializer
from core import store_settings
from core.api.serializers import ErrorResponseSerializer
from loyalty.serializers.loyalty import LoyaltySummarySerializer
from loyalty.services import LoyaltyService
from order.lifecycle.service import OrderLifecycleService
from order.models.order import Order
from order.serializers.order import OrderSerializer
from order.serializers.order_detail import OrderDetailSerializer
from product.models.favourite import ProductFavourite
from tenant.customer_accounts import customer_accounts_on
from tenant.features import feature_gates
from tenant.internal import InternalTokenAuthentication, IsInternalCaller
from tenant.permissions import (
    IsAgentCommerceEnabled,
    IsAgentCommerceRuntimeEnabled,
    IsCustomerAccountsEnabled,
)

# Agents want "my recent items", not a paginated browse — cap the lists.
AGENT_ORDERS_LIMIT = 20
AGENT_FAVOURITES_LIMIT = 30


class AgentTokenAuthentication(TokenAuthentication):
    """allauth's TokenAuthentication with a WWW-Authenticate challenge.

    Without ``authenticate_header`` DRF renders missing/invalid
    credentials as 403 instead of 401 — and the agent gateway relies on
    the 401 to distinguish a bad token (re-run OAuth, RFC 9728
    challenge) from a valid token that merely lacks a scope (403).

    A client linking through the store's MCP server binds its token to
    that server (RFC 8707, which MCP requires), and the gateway forwards
    the token here, because this API is what ``/mcp`` reads. allauth
    compares a token's resources with the URL it reached, so it refused
    every such token as an invalid target. This compares them with the
    store's MCP server instead, which still refuses a token bound to
    another store's. Such a token is invalid here, not short of a scope,
    so it answers 401 and the client links again. The rest is allauth's
    own ``authenticate``.

    Every token this provider issues on a store host is a shopper's, so
    none is looked at while the store has customer accounts off
    (``tenant.customer_accounts``): the request goes on unauthenticated.
    """

    def authenticate(self, request):
        if not customer_accounts_on():
            return None
        valid, orequest = get_server().verify_request(
            *extract_params(request), scopes=[]
        )
        if not valid:
            return None
        if orequest.user is None:
            # A token that names no person (a machine grant) is nobody's
            # link: the views read ``request.user``.
            raise AuthenticationFailed("The token names no account.")
        access_token = get_validator_context().access_token
        resources = access_token.get_resources() if access_token else []
        if resources and not is_resources_subset(
            [store_mcp_resource()], resources
        ):
            raise AuthenticationFailed("Invalid target resource.")
        return orequest.user, access_token

    def authenticate_header(self, request):
        return 'Bearer realm="agent"'


class AgentTokenScheme(OpenApiAuthenticationExtension):
    """``AgentTokenAuthentication`` in the OpenAPI schema: a shopper's
    OAuth access token from the store's issuer, ``Authorization: Bearer``
    (``agentAuth``)."""

    target_class = "agent.views.AgentTokenAuthentication"
    name = "agentAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "description": (
                "An access token the store issued to an AI agent for a "
                "shopper, bound to this store's /mcp."
            ),
        }


class AgentInternalOrderView(APIView):
    """An order as the agent gateway reads it for its own work.

    The gateway tells a platform about an order for as long as the order
    moves, which outlives what a guest's uuid opens
    (``Order.opens_for_guest``). So its own reads, of a uuid it holds
    because it placed the order, prove the gateway with its shared secret.
    A uuid that a client hands the gateway never comes here: those go to
    the guest route and keep its limit.

    Other services hold the same secret, so only an order an agent placed
    is served. A caller without the secret, and any other order, gets the
    404 an unknown order gets, so the route does not advertise itself.
    """

    authentication_classes = [InternalTokenAuthentication]
    permission_classes = [IsInternalCaller]
    throttle_classes = []

    @extend_schema(
        operation_id="getAgentInternalOrder",
        responses={
            200: OrderDetailSerializer,
            404: ErrorResponseSerializer,
        },
        summary="Read an order (agent gateway only)",
        description=(
            "An order the agent gateway placed. Requires the gateway's "
            "shared secret in `X-Internal-Token`; any other caller or "
            "order gets 404."
        ),
        tags=["Agent"],
    )
    def get(self, request: Request, uuid) -> Response:
        try:
            order = OrderLifecycleService.get_agent_order_by_uuid(uuid)
        except Order.DoesNotExist as e:
            raise NotFound from e
        return Response(OrderDetailSerializer(order).data)


class AgentInternalBrandGuideView(APIView):
    """The store's brand guide as the agent gateway reads it for shoppers' chat.

    Gated by the gateway's shared secret (404 to anyone else), with the store
    resolved from the request host. Answers ``{"enabled": false}`` while
    ``CHAT_BRAND_GUIDE_ENABLED`` is off or no guide is saved; otherwise
    returns ``revision``, ``formOfAddress``, ``neverTranslate`` and, for each
    language the store serves, ``about``, ``tone`` and ``examples`` — never
    ``avoid``, never unserved languages, never staff metadata.
    """

    authentication_classes = [InternalTokenAuthentication]
    permission_classes = [IsInternalCaller]
    throttle_classes = []

    @extend_schema(
        operation_id="getAgentInternalBrandGuide",
        responses={
            200: ChatBrandGuideSerializer,
            404: ErrorResponseSerializer,
        },
        summary="Read the store's brand guide for shoppers' chat (agent gateway only)",
        description=(
            "The store's brand guide for the shoppers' chat assistant. "
            "Requires the gateway's shared secret in `X-Internal-Token`; any "
            'other caller gets 404. Returns `{"enabled": false}` while '
            "`CHAT_BRAND_GUIDE_ENABLED` is off or no guide is saved."
        ),
        tags=["Agent"],
    )
    def get(self, request: Request) -> Response:
        enabled = bool(store_settings.store_setting("CHAT_BRAND_GUIDE_ENABLED"))
        guide = BrandGuide.objects.first() if enabled else None
        payload = brand_guide.serialize_chat_guide(guide, enabled=enabled)
        return Response(ChatBrandGuideSerializer(payload).data)


class AgentAPIView(APIView):
    """Base for agent-facing resources under ``/api/v1/agent/``.

    OIDC bearer tokens ONLY (``allauth.idp`` — never Knox or session
    auth): the agent surface stays isolated from the storefront auth
    stack, so a linked agent can reach exactly the scoped resources
    below and nothing else.

    Tenant scoping is structural rather than a permission: the OIDC
    token tables live in the tenant schema (``allauth.idp.oidc`` is in
    TENANT_APPS), so a token issued by one store cannot be found — let
    alone validated — on another's host, and the resources below are
    read from the same schema.

    These views used to add ``HasTenantAccess`` on top. That required a
    ``UserTenantMembership``, which is a public-schema row keyed to a
    public user id; shoppers are created in the tenant schema and can
    hold none, so the check denied every legitimate customer.
    Membership is a staff concept (see ``src/tenant/membership.py``).
    """

    authentication_classes = [AgentTokenAuthentication]

    def get_permissions(self):
        # Effective agent-commerce gate (plan flag AND merchant
        # runtime setting) — mirrors the folded TenantConfig value the
        # gateway enforces on its own routes. Every view here acts for a
        # linked shopper, so a store without customer accounts serves none.
        return [
            IsAgentCommerceEnabled(),
            IsAgentCommerceRuntimeEnabled(),
            IsCustomerAccountsEnabled(),
            *super().get_permissions(),
        ]


class AgentMeView(AgentAPIView):
    permission_classes = [
        TokenPermission.has_scope("profile"),
    ]

    @extend_schema(
        operation_id="getAgentProfile",
        responses=AgentProfileSerializer,
        summary="Linked account profile (agent surface)",
        description=(
            "Identity of the shopper who linked their account to the "
            "calling AI agent. Requires an OIDC access token with the "
            "`profile` scope. The agent gateway also uses this endpoint "
            "to validate bearer tokens."
        ),
        tags=["Agent"],
    )
    def get(self, request: Request) -> Response:
        user = request.user
        assert user.is_authenticated
        serializer = AgentProfileSerializer(
            {
                "id": user.id,
                "email": user.email,
                "first_name": user.first_name or "",
                "last_name": user.last_name or "",
            }
        )
        return Response(serializer.data)


class AgentOrdersView(AgentAPIView):
    permission_classes = [
        TokenPermission.has_scope(SCOPE_ORDERS_READ),
    ]

    @extend_schema(
        operation_id="listAgentOrders",
        responses=OrderSerializer(many=True),
        summary="Linked account's recent orders (agent surface)",
        description=(
            "The linked shopper's most recent orders (newest first, "
            f"capped at {AGENT_ORDERS_LIMIT}). Requires the "
            "`orders:read` scope."
        ),
        tags=["Agent"],
    )
    def get(self, request: Request) -> Response:
        # TokenPermission guarantees an authenticated user, but the
        # static ``request.user.pk`` type stays ``Any | None``.
        orders = OrderLifecycleService.get_user_orders(
            request.user.pk  # ty: ignore[invalid-argument-type]
        )[:AGENT_ORDERS_LIMIT]
        serializer = OrderSerializer(
            orders, many=True, context={"request": request}
        )
        return Response(serializer.data)


class AgentFavouritesView(AgentAPIView):
    # The store's own switch first: with favourites off an agent finds
    # none, as the storefront does.
    permission_classes = [
        *feature_gates("favourites"),
        TokenPermission.has_scope(SCOPE_FAVOURITES_READ),
    ]

    @extend_schema(
        operation_id="listAgentFavourites",
        responses=AgentFavouriteSerializer(many=True),
        summary="Linked account's favourite products (agent surface)",
        description=(
            "The linked shopper's favourited products (newest first, "
            f"active products only, capped at {AGENT_FAVOURITES_LIMIT}) "
            "— the basis for personalised recommendations. Requires "
            "the `favourites:read` scope."
        ),
        tags=["Agent"],
    )
    def get(self, request: Request) -> Response:
        favourites = (
            ProductFavourite.objects.filter(
                user=request.user, product__active=True
            )
            .select_related("product")
            .prefetch_related("product__translations")
            .order_by("-created_at")[:AGENT_FAVOURITES_LIMIT]
        )
        rows = []
        for favourite in favourites:
            product = favourite.product
            price = product.final_price
            rows.append(
                {
                    "product_id": product.id,
                    "name": product.safe_translation_getter(
                        "name", any_language=True
                    )
                    or "",
                    "final_price": str(price.amount),
                    "effective_price": product.effective_price,
                    "prior_price": product.prior_price,
                    "announced_discount_percent": (
                        product.announced_discount_percent
                    ),
                    "reduction_started_at": product.reduction_started_at,
                    "price_per_unit": product.price_per_unit,
                    "currency": str(price.currency),
                    "in_stock": product.stock > 0,
                    "added_at": favourite.created_at,
                }
            )
        serializer = AgentFavouriteSerializer(rows, many=True)
        return Response(serializer.data)


class AgentLoyaltyView(AgentAPIView):
    # Plan flag and the store's switch, as on /loyalty: with the
    # programme off an agent finds no points either.
    permission_classes = [
        *feature_gates("loyalty"),
        TokenPermission.has_scope(SCOPE_LOYALTY_READ),
    ]

    @extend_schema(
        operation_id="getAgentLoyaltySummary",
        responses=LoyaltySummarySerializer,
        summary="Linked account's loyalty summary (agent surface)",
        description=(
            "Points balance, XP, level and tier of the linked shopper. "
            "Requires the `loyalty:read` scope."
        ),
        tags=["Agent"],
    )
    def get(self, request: Request) -> Response:
        serializer = LoyaltySummarySerializer(
            # An agent's order replaces none of the cart's unpaid orders (it
            # is refused beside one), so what they hold is not to spend.
            LoyaltyService.get_user_summary(request.user, without=()),
            context={"request": request},
        )
        return Response(serializer.data)
