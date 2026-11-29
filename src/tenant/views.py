from __future__ import annotations

import logging
from secrets import compare_digest

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Prefetch
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import (
    action,
    api_view,
    authentication_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from tenant.ai_providers import serialize_ai_profile
from tenant.ai_usage import AIBudget, budget, record_usage
from tenant.cache import tenant_resolve_key
from tenant.legal_identity import (
    merchant_legal_identity,
    missing_disclosure_fields,
)
from tenant.lifecycle import (
    DestroyRefused,
    activate_tenant,
    destroy_tenant,
    is_protected_tenant,
    suspend_tenant,
)
from tenant.membership import get_current_tenant
from tenant.models import Tenant, TenantDomain, UserTenantMembership
from tenant.serializers import (
    AIBudgetSerializer,
    AIUsageReportSerializer,
    MerchantLegalIdentitySerializer,
    TenantAdminSerializer,
    TenantConfigSerializer,
    TenantLifecycleStateSerializer,
    TenantSuspendRequestSerializer,
)

logger = logging.getLogger(__name__)

TENANT_RESOLVE_CACHE_TTL = 3600  # 1 hour


def _is_gateway(request: Request) -> bool:
    """True when the caller proves it is the agent gateway via the
    shared internal secret (the same one the order-event push uses).
    """
    secret = settings.AGENT_GATEWAY_INTERNAL_SECRET
    token = request.headers.get("X-Internal-Token", "")
    # Compare BYTES, not str: `compare_digest` raises TypeError on a
    # str containing a non-ASCII character, and Django decodes header
    # bytes with latin-1 — so any byte >= 0x80 in the header turned a
    # "withhold and 404" into an unhandled 500, which is both an
    # existence oracle for an endpoint that deliberately hides itself
    # and a stream of fake incidents in the error tracker.
    return bool(secret) and compare_digest(
        token.encode("utf-8", "surrogateescape"),
        secret.encode("utf-8", "surrogateescape"),
    )


# `@extend_schema` over `@api_view` is drf-spectacular's own documented
# pattern (see its FAQ). The suppressions on the decorators below are a ty
# limitation, not a defect here: `djangorestframework-stubs` declares
# `AsView` as `Protocol[_View]` with `__call__: _View` — an attribute
# annotated with the class's own TypeVar — and ty will not resolve that
# into callability when checking `TypeVar F, bound=Callable[..., Any]`.
# Reduced to 25 lines with no Django involved: the same Protocol with a
# concrete `__call__: Callable[..., Any]` passes, the generic form fails.
# Upstream master still declares it the same way, so a stubs bump does
# not help. Suppressed per line rather than per file so real
# argument-type errors in these modules are still reported.
@extend_schema(  # ty: ignore[invalid-argument-type]
    responses=TenantConfigSerializer,
    parameters=[
        OpenApiParameter(
            name="domain",
            type=str,
            location=OpenApiParameter.QUERY,
            required=True,
        ),
    ],
    tags=["Tenant"],
)
@api_view(["GET"])
@permission_classes([AllowAny])
def tenant_resolve(request: Request) -> Response:
    domain = request.query_params.get("domain", "")
    if not domain:
        return Response(
            {
                "detail": "domain query parameter is required.",
                "code": "domain_required",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    # One indexed query on every call, cache hit or not: the row carries
    # ``cache_generation``, which is part of the key
    # (``tenant.cache.tenant_resolve_key``), so a committed tenant,
    # domain, pay-way or setting write is never answered from the entry
    # cached before it, and no delete has to reach Redis for that to
    # hold. ``tenant__is_active`` is enforced per call for the same
    # reason. What the cache saves is the serializer, the expensive
    # part. The key also carries the payload SHAPE, so a serializer
    # field addition is never served from an entry cached before it.
    tenant_domain = (
        TenantDomain.objects.select_related("tenant")
        .filter(domain=domain, tenant__is_active=True)
        .first()
    )
    if tenant_domain is None:
        return Response(
            {"detail": "Store not found.", "code": "store_not_found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    tenant = tenant_domain.tenant

    cache_key = tenant_resolve_key(domain, tenant)
    data = cache.get(cache_key)
    if data is None:
        data = TenantConfigSerializer(tenant).data
        cache.set(cache_key, data, TENANT_RESOLVE_CACHE_TTL)

    # Secrets ride only on internally-authenticated responses and are
    # never cached — the cache holds exactly the public payload. The
    # HTTP layer has to know that too: the body varies on the token
    # header, so a shared cache must key on it and never store the
    # secret-bearing variant.
    is_gateway = _is_gateway(request)
    if is_gateway:
        data = {
            **data,
            "acp_bearer_token": tenant.acp_bearer_token or "",
            "ai_profile": serialize_ai_profile(tenant),
        }
    response = Response(data)
    patch_vary_headers(response, ("X-Internal-Token",))
    if is_gateway:
        response["Cache-Control"] = "private, no-store"
    return response


def _budget_response(answer: AIBudget) -> Response:
    response = Response(AIBudgetSerializer(answer).data)
    response["Cache-Control"] = "private, no-store"
    return response


@extend_schema(
    methods=["GET"],
    parameters=[
        OpenApiParameter(
            name="schema_name",
            type=str,
            location=OpenApiParameter.QUERY,
            required=True,
        ),
        OpenApiParameter(
            name="X-Internal-Token",
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description=(
                "The agent gateway's shared secret. A request without it "
                "is answered 404."
            ),
        ),
    ],
    responses=AIBudgetSerializer,
    tags=["Tenant"],
    description=(
        "The store's AI tokens this calendar month and its budget. For "
        "the agent gateway only: it must send the shared secret in "
        "`X-Internal-Token`; any other caller gets 404."
    ),
)
@extend_schema(  # ty: ignore[invalid-argument-type]
    methods=["POST"],
    parameters=[
        OpenApiParameter(
            name="X-Internal-Token",
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description=(
                "The agent gateway's shared secret. A request without it "
                "is answered 404."
            ),
        ),
    ],
    request=AIUsageReportSerializer,
    responses=AIBudgetSerializer,
    tags=["Tenant"],
    description=(
        "Records one model turn made with the store's own AI key and "
        "answers the month after it. For the agent gateway only: it must "
        "send the shared secret in `X-Internal-Token`; any other caller "
        "gets 404."
    ),
)
@api_view(["GET", "POST"])
# The shared secret is the only credential, checked in the view (404
# otherwise), like the gateway's order read (``agent.views``): no session
# or token authentication, and no anonymous throttle on a call the
# gateway makes on every chat turn.
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def tenant_ai_usage(request: Request) -> Response:
    """The agent gateway's record of a store's AI usage and budget.

    Django is the one record (``tenant.ai_usage``): the gateway asks
    before a turn whether the store may start one, and reports the
    tokens after it. Hidden behind 404 like ``internal_domains``.
    """
    from django.http import Http404

    if not _is_gateway(request):
        raise Http404
    if request.method == "GET":
        schema_name = request.query_params.get("schema_name", "")
        payload = None
    else:
        payload = AIUsageReportSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        schema_name = payload.validated_data["schema_name"]
    tenant = Tenant.objects.filter(
        schema_name=schema_name, is_active=True
    ).first()
    if tenant is None:
        raise Http404
    if payload is None:
        return _budget_response(budget(tenant))
    data = payload.validated_data
    return _budget_response(
        record_usage(
            tenant,
            feature=data["feature"],
            model=data["model"],
            input_tokens=data["input_tokens"],
            output_tokens=data["output_tokens"],
        )
    )


@extend_schema(exclude=True)  # ty: ignore[invalid-argument-type]
@api_view(["GET"])
@permission_classes([AllowAny])
def internal_domains(request: Request) -> Response:
    """All active tenants' domains — for internal services only.

    The media-stream service refreshes its CORS / upstream-validation
    allowlists from this payload instead of a frozen env var, so
    onboarding a tenant domain needs no media-stream restart. Gated by
    the internal-services token (same header contract as the gateway's
    tenant-resolve secret channel); anonymous callers get 404 so the
    endpoint's existence is not advertised.

    Payload: registered TenantDomain rows of active, non-suspended
    tenants PLUS the derived ``api.`` / ``assets.`` / ``static.``
    service subdomains of each primary domain (the infra TEMPLATE
    provisions those for every tenant).
    """
    if not _is_gateway(request):
        from django.http import Http404

        raise Http404

    from tenant.internal import build_domains_payload

    return Response(build_domains_payload())


@extend_schema(  # ty: ignore[invalid-argument-type]
    responses={
        200: {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "schemaName": {"type": "string"},
                    "name": {"type": "string"},
                    "storeName": {"type": "string"},
                    "primaryDomain": {"type": "string"},
                    "role": {
                        "type": "string",
                        "enum": ["staff", "admin", "owner"],
                    },
                },
            },
        },
    },
    tags=["Tenant"],
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_memberships(request: Request) -> Response:
    """List the tenants the authenticated STAFF user has access to.

    Used to build the operator's tenant switcher and decide which admin
    links to render (OWNER/ADMIN/STAFF unlock different surfaces).

    Answers only in the public schema. Memberships are a platform-wide
    table keyed by a PUBLIC user id, while a request on a tenant host
    authenticates against that tenant's OWN user table — where the same
    id belongs to a different person. Filtering by that id would list
    stores the caller has nothing to do with. Customers hold no
    memberships at all (see ``src/tenant/membership.py``), so an empty list
    is the correct answer for every shopper.
    """
    if get_current_tenant() is not None:
        return Response([])

    # Prefetch ONLY the primary domain so the inline loop doesn't
    # re-query — ``.filter(is_primary=True).first()`` on a prefetched
    # related manager triggers a fresh query and discards the prefetch.
    memberships = (
        UserTenantMembership.objects.filter(
            user=request.user, is_active=True, tenant__is_active=True
        )
        .select_related("tenant")
        .prefetch_related(
            Prefetch(
                "tenant__domains",
                queryset=TenantDomain.objects.filter(is_primary=True),
                to_attr="_primary_domains",
            )
        )
    )

    out = []
    for m in memberships:
        primary_domains = getattr(m.tenant, "_primary_domains", [])
        primary = primary_domains[0] if primary_domains else None
        out.append(
            {
                "schemaName": m.tenant.schema_name,
                "name": m.tenant.name,
                "storeName": m.tenant.store_name or m.tenant.name,
                "primaryDomain": primary.domain if primary else "",
                "role": m.role,
            }
        )
    return Response(out)


class IsPlatformOperator(IsAdminUser):
    """Superuser, authenticated through the platform staff backend.

    ``TenantAdminSerializer`` returns EVERY tenant's Stripe secret key,
    Viva and ACS credentials, BoxNow secrets, Meta CAPI token and the
    chat/ACP bearer tokens. ``IsAdminUser`` alone gated that on
    ``is_staff``, which is:

    - ambiguous across schemas — ``is_staff`` is an attribute of
      whichever user table served the request, and pks are not unique
      between schemas; and
    - far too broad — onboarding a tenant requires giving its operator a
      public ``is_staff`` account (that is how ``PlatformStaffBackend``
      lets them into their own admin), and that same account could then
      read every OTHER merchant's payment credentials.

    Reading the whole platform's credential set is an owner operation,
    so require a superuser whose session was minted by
    ``PlatformStaffBackend`` — the same gate ``MyAdminSite`` uses, for
    the same pk-collision reason.
    """

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        if not getattr(request.user, "is_superuser", False):
            return False
        from tenant.auth_backends import (
            is_platform_staff_session,
        )

        return is_platform_staff_session(request)


class TenantAdminViewSet(viewsets.ModelViewSet):
    queryset = Tenant.objects.all()
    serializer_class = TenantAdminSerializer
    permission_classes = [IsPlatformOperator]

    def _require_public_schema(self):
        if connection.schema_name != "public":
            # Returning 404 instead of 403 hides the endpoint's existence
            # from tenants that have no business knowing it's there.
            # A 403 leaks the URL surface
            # to anyone hitting the API on a tenant domain.
            from django.http import Http404

            raise Http404

    def get_queryset(self):
        if connection.schema_name != "public":
            return Tenant.objects.none()
        return super().get_queryset()

    def update(self, request, *args, **kwargs):
        self._require_public_schema()
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        """Destroy a tenant through the SAME path as the admin action.

        This used to call DRF's ``perform_destroy`` -> ``instance.delete()``
        with no ``force_drop``. ``auto_drop_schema`` is False (the
        django-tenants default and never overridden here), so the row
        vanished while the ENTIRE Postgres schema stayed behind — plus
        its files and search indexes. Two destroy verbs, one of which
        quietly orphaned everything it claimed to remove.

        ``lifecycle.destroy_tenant`` is now the only implementation:
        schema and files erased, invoices retained under their statutory
        period, erasure recorded in ``TenantArchive``.
        """
        self._require_public_schema()
        tenant = self.get_object()
        try:
            result = destroy_tenant(
                tenant, actor=getattr(request.user, "email", "") or ""
            )
        except DestroyRefused as exc:
            # Protected, still live, inside the suspension cooldown, or with
            # tasks still running in it — the gates are the lifecycle
            # function's, not this view's. The client gets the gate as a
            # stable code, never the exception.
            logger.warning("Tenant destroy refused: %s", exc)
            raise ValidationError(
                {"detail": _("This tenant cannot be destroyed right now.")},
                code=f"tenant_destroy_{exc.refusal}",
            ) from exc
        return Response(
            {
                "schemaName": result["schema_name"],
                "retentionUntil": result["retention_until"],
                "indexesDropped": result["indexes_dropped"],
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=TenantSuspendRequestSerializer,
        responses=TenantLifecycleStateSerializer,
        summary="Suspend a store",
        description=(
            "Take a store offline through the lifecycle path: records"
            " `suspendedAt` (the anchor for the destroy cooldown) and"
            " `suspendedReason`, and flushes the store's processed images"
            " from the media cache. Refused for protected tenants."
        ),
    )
    @action(detail=True, methods=["POST"])
    def suspend(self, request, pk=None):
        """Suspend through ``lifecycle.suspend_tenant``, never by field write.

        This exists because ``is_active`` used to be writable on the
        serializer, and that write did none of what suspension means:
        no ``suspended_at``, so the destroy gate read the store as
        "not_suspended" forever; no media flush, so it kept serving
        images for the cache TTL; and no protected-tenant refusal.
        """
        self._require_public_schema()
        tenant = self.get_object()
        request_serializer = TenantSuspendRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        changed = suspend_tenant(
            tenant, reason=request_serializer.validated_data["reason"]
        )
        if not changed and is_protected_tenant(tenant):
            raise ValidationError(
                {"detail": "This tenant is protected and cannot be suspended."},
                code="tenant_protected",
            )
        tenant.refresh_from_db()
        return Response(
            TenantLifecycleStateSerializer(
                {"changed": changed, "tenant": tenant}
            ).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        request=None,
        responses=TenantLifecycleStateSerializer,
        summary="Reactivate a suspended store",
        description=(
            "Bring a store back online through the lifecycle path:"
            " clears `suspendedAt` and `suspendedReason` together, so the"
            " destroy cooldown is not left anchored in the past. Refused"
            " for protected tenants."
        ),
    )
    @action(detail=True, methods=["POST"])
    def activate(self, request, pk=None):
        """Reactivate through ``lifecycle.activate_tenant``.

        Clearing the anchor is the half a bare ``is_active = True`` left
        undone: a later genuine suspension then kept the OLD
        ``suspended_at``, so the 24h cooldown that makes a mistaken
        suspension reversible was already spent at the moment of
        suspension (measured: a 30-day-old anchor, ``destroy_refusal``
        of ``None``).
        """
        self._require_public_schema()
        tenant = self.get_object()

        changed = activate_tenant(tenant)
        if not changed:
            raise ValidationError(
                {"detail": "This tenant is protected and cannot be activated."},
                code="tenant_protected",
            )
        tenant.refresh_from_db()
        return Response(
            TenantLifecycleStateSerializer(
                {"changed": changed, "tenant": tenant}
            ).data,
            status=status.HTTP_200_OK,
        )


@extend_schema(  # ty: ignore[invalid-argument-type]
    responses=MerchantLegalIdentitySerializer,
    description=(
        "The seller identity the storefront is legally required to "
        "publish: e-Commerce Directive 2000/31/EC art. 5(1) and, for "
        "Greek merchants, N. 4919/2022 art. 22 §3-4."
    ),
    tags=["Tenant"],
)
@api_view(["GET"])
@permission_classes([AllowAny])
def merchant_legal_identity_view(request: Request) -> Response:
    """Publish the current tenant's legal identity.

    Deliberately NOT folded into ``tenant_resolve``: that endpoint
    answers from the PUBLIC schema (it resolves a domain to a Tenant row
    and may be called via any tenant's host), while this data lives in
    the tenant schema's ``extra_settings``. Serving it there would mean
    a cross-schema read on the hottest path in the stack, keyed by a
    cache whose invalidation fires from the public schema.

    Cached per tenant: the identity changes when a merchant edits a
    setting, which is rare, and this is fetched on page renders.
    """
    identity = merchant_legal_identity()
    missing = missing_disclosure_fields(identity)
    payload = {
        **identity,
        "missing_fields": missing,
        "is_complete": not missing,
    }
    return Response(
        MerchantLegalIdentitySerializer(payload).data,
        status=status.HTTP_200_OK,
    )
