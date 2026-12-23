"""Internal-service surface: shared helpers + host-agnostic middleware.

Cluster-internal consumers (the media-stream service, the deployment
recorder) dial ``backend-service`` directly — a Host no ``TenantDomain``
row can match, so ``TenantMainMiddleware`` would 404 the request before
any view runs. ``InternalRoutesMiddleware`` answers the internal route
table BEFORE tenant resolution (same placement rationale as
``HealthProbeMiddleware``): every route in the table is internal-token
authenticated and reads or writes only SHARED tables, so the request host
is irrelevant to it. The DRF views in ``src/tenant/views.py`` and
``src/releases/views.py`` share the same helpers and keep serving
host-routed callers (and the test client).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from secrets import compare_digest

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest, HttpResponse, JsonResponse
from django_tenants import utils as tenant_utils
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission

from tenant.models import Tenant, TenantDomain
lazy from releases.sync import (
    INTERNAL_RELEASES_SYNC_PATH,
    handle_sync_request,
)

INTERNAL_DOMAINS_PATH = "/api/v1/tenant/internal/domains"


def is_internal_caller(token: str, *, secret: str) -> bool:
    """Constant-time check of an inbound internal-service token against
    ``secret`` (empty secret always refuses)."""
    # Compare BYTES, not str: `compare_digest` raises TypeError on a
    # str containing a non-ASCII character, and Django decodes header
    # bytes with latin-1 — so any byte >= 0x80 in the header turned a
    # "withhold and 404" into an unhandled 500, which is both an
    # existence oracle for an endpoint that deliberately hides itself
    # and a stream of fake incidents in the error tracker.
    return bool(secret) and compare_digest(
        (token or "").encode("utf-8", "surrogateescape"),
        secret.encode("utf-8", "surrogateescape"),
    )


#: ``request.auth`` of a request that proved the internal-services token.
INTERNAL_CALLER = "internal-caller"


class InternalTokenAuthentication(BaseAuthentication):
    """The internal-services token (``X-Internal-Token``) as a DRF
    credential: the agent gateway's calls on its own routes.

    No person is behind it, so the user stays anonymous and
    ``request.auth`` is ``INTERNAL_CALLER``. A missing or wrong token
    authenticates nothing; ``IsInternalCaller`` then answers 404.
    """

    def authenticate(self, request):
        if is_internal_caller(
            request.headers.get("X-Internal-Token", ""),
            secret=settings.AGENT_GATEWAY_INTERNAL_SECRET,
        ):
            return AnonymousUser(), INTERNAL_CALLER
        return None


class IsInternalCaller(BasePermission):
    """Only a request that proved the internal-services token. Anyone else
    gets 404, so the route does not advertise itself."""

    def has_permission(self, request, view) -> bool:
        if request.auth != INTERNAL_CALLER:
            raise NotFound
        return True


def is_gateway_caller(request: HttpRequest) -> bool:
    """True when the agent gateway sent *request*: it presents the secret
    the two share in ``X-Internal-Gateway``, on every call it makes."""
    return is_internal_caller(
        request.headers.get("X-Internal-Gateway", ""),
        secret=settings.AGENT_GATEWAY_INTERNAL_SECRET,
    )


def is_storefront_caller(request: HttpRequest) -> bool:
    """True when the storefront's server sent *request*: it presents the
    secret the two share, ``NUXT_CACHE_PURGE_TOKEN``, in
    ``X-Internal-Token``.

    ``X-Origin-Verify`` cannot say this: our Cloudflare stamps it on every
    visitor's own request too.
    """
    return is_internal_caller(
        request.headers.get("X-Internal-Token", ""),
        secret=settings.NUXT_CACHE_PURGE_TOKEN,
    )


class StorefrontTokenAuthentication(BaseAuthentication):
    """The storefront server's secret as a DRF credential, for routes only
    it may call. A request without it authenticates nothing and
    ``IsInternalCaller`` answers 404."""

    def authenticate(self, request):
        if is_storefront_caller(request):
            return AnonymousUser(), INTERNAL_CALLER
        return None


class StorefrontTokenScheme(OpenApiAuthenticationExtension):
    """``StorefrontTokenAuthentication`` in the OpenAPI schema
    (``storefrontToken``)."""

    target_class = "tenant.internal.StorefrontTokenAuthentication"
    name = "storefrontToken"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "X-Internal-Token",
            "description": (
                "The secret the storefront's server shares with the API. "
                "A request without it is answered 404."
            ),
        }


class InternalTokenScheme(OpenApiAuthenticationExtension):
    """``InternalTokenAuthentication`` in the OpenAPI schema
    (``internalToken``)."""

    target_class = "tenant.internal.InternalTokenAuthentication"
    name = "internalToken"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "X-Internal-Token",
            "description": (
                "The internal services' shared secret (the agent gateway). "
                "A request without it is answered 404."
            ),
        }


def build_domains_payload() -> dict:
    """The tenant state media-stream serves by.

    Both lists follow the one rule ``SuspendedTenantMiddleware`` applies
    to a store's own requests, ``is_active``, so every store is in
    exactly one of them.

    ``domains``: active tenants' domains + derived api./assets./static.
    service subdomains of each primary domain (the infra TEMPLATE
    provisions those for every tenant).

    ``suspendedSchemas``: the stores that must not be served. media-stream
    refuses their images. A deny list, not an allow list: a store created
    between two polls is served at once, and an empty list (or a feed
    media-stream cannot read) refuses nothing.
    """
    rows = TenantDomain.objects.filter(tenant__is_active=True).values_list(
        "domain", "is_primary"
    )

    domains: set[str] = set()
    for domain, is_primary in rows:
        domains.add(domain)
        if is_primary:
            domains.update(
                {f"api.{domain}", f"assets.{domain}", f"static.{domain}"}
            )
    suspended = (
        Tenant.objects.filter(is_active=False)
        .exclude(schema_name=tenant_utils.get_public_schema_name())
        .values_list("schema_name", flat=True)
    )
    return {"domains": sorted(domains), "suspendedSchemas": sorted(suspended)}


def _handle_domains(_request: HttpRequest) -> HttpResponse:
    return JsonResponse(build_domains_payload())


@dataclass(frozen=True)
class _InternalRoute:
    method: str
    path: str
    secret: Callable[[], str]
    handler: Callable[[HttpRequest], HttpResponse]


def _internal_routes() -> tuple[_InternalRoute, ...]:
    return (
        _InternalRoute(
            method="GET",
            path=INTERNAL_DOMAINS_PATH,
            secret=lambda: settings.AGENT_GATEWAY_INTERNAL_SECRET,
            handler=_handle_domains,
        ),
        _InternalRoute(
            method="PUT",
            path=INTERNAL_RELEASES_SYNC_PATH,
            secret=lambda: settings.RELEASES_SYNC_SECRET,
            handler=handle_sync_request,
        ),
    )


class InternalRoutesMiddleware:
    """Serve internal-token-gated routes host-agnostically.

    MIDDLEWARE placement: after ``HealthProbeMiddleware``, BEFORE
    ``TenantMainMiddleware``.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        for route in _internal_routes():
            if request.method == route.method and request.path == route.path:
                token = request.headers.get("X-Internal-Token", "")
                if not is_internal_caller(token, secret=route.secret()):
                    # Same posture as the DRF views: existence not advertised.
                    return JsonResponse(
                        {"detail": "Not found.", "code": "not_found"},
                        status=404,
                    )
                with tenant_utils.schema_context(
                    tenant_utils.get_public_schema_name()
                ):
                    return route.handler(request)
        return self.get_response(request)
