from __future__ import annotations

import logging

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.core.internal.httpkit import HTTP_USER_AGENT_MAX_LENGTH
from allauth.headless import app_settings as headless_settings
from allauth.usersessions.internal import usersessionkit
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection
from django.http import Http404, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.urls import set_urlconf
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_tenants import utils as tenant_utils
from django_tenants.middleware.main import TenantMainMiddleware
from django_tenants.utils import get_public_schema_name
lazy from allauth.usersessions.models import UserSession

from core.session_store import settle
from tenant import auth_backends, membership
from tenant.cache import tenant_domains_key
from tenant.customer_accounts import customer_accounts_on
from tenant.models import Tenant
from tenant.permissions import IsCustomerAccountsEnabled, log_refusal
lazy from urls import CUSTOMER_IDENTITY_VIEWS

logger = logging.getLogger(__name__)

TENANT_DOMAINS_CACHE_TTL = 300  # 5 minutes


def tenant_domain_set(tenant) -> set[str]:
    """The tenant's registered hostnames, cached schema-independently.

    Keyed by the tenant's ``cache_generation`` (``tenant.cache``), which
    every ``TenantDomain`` write bumps: a removed domain stops being
    trusted by the next request, whether or not Redis was reachable
    when it was removed. *tenant* is the row ``TenantMainMiddleware``
    loaded for this request, so the generation costs no query. A
    ``FakeTenant`` (``schema_context``) carries no ``domains`` manager
    and owns no hostnames.
    """
    manager = getattr(tenant, "domains", None)
    if manager is None:
        return set()
    cache_key = tenant_domains_key(tenant)
    domains = cache.get(cache_key)
    if domains is None:
        domains = set(manager.values_list("domain", flat=True))
        cache.set(cache_key, domains, TENANT_DOMAINS_CACHE_TTL)
    return domains


def _origin_schemes() -> tuple[str, ...]:
    """``https`` only, plus ``http`` under ``DEBUG``.

    A credentialed origin must be at least as secure as the credential:
    production storefronts are HTTPS-only (SSL redirect + HSTS) and the
    session cookie is ``Secure``, so a plain-http origin can never carry
    a legitimate session there — trusting it would only serve someone
    able to answer for the tenant's hostname over http. Local
    development runs the storefront over http, hence the ``DEBUG`` door.
    """
    return ("https", "http") if settings.DEBUG else ("https",)


def origin_belongs_to_tenant(tenant, origin: str) -> bool:
    """True when *origin* is an admitted scheme (``_origin_schemes``)
    plus one of the tenant's registered domains.

    ONE rule for CSRF (``TenantCsrfMiddleware``) and CORS
    (``tenant.signals.allow_tenant_origin``): a browser on the tenant's
    storefront may make credentialed requests to the tenant's API and
    nobody else may.
    """
    if not origin or tenant is None:
        return False
    schemes = _origin_schemes()
    return any(
        origin == f"{scheme}://{domain}"
        for domain in tenant_domain_set(tenant)
        for scheme in schemes
    )


class TenantCsrfMiddleware(CsrfViewMiddleware):
    """Dynamic CSRF trusted origins per tenant domain."""

    def _origin_verified(self, request):
        if super()._origin_verified(request):
            return True
        return origin_belongs_to_tenant(
            getattr(connection, "tenant", None),
            request.META.get("HTTP_ORIGIN", ""),
        )


class SuspendedTenantMiddleware:
    """Refuse every request for a suspended store.

    ``suspend_tenant`` sets ``is_active=False``, and five consumers
    honour it — ``src/tenant/views.py`` resolve 404s, the internal domains
    feed skips it, the WebSocket middleware closes 4004, the Celery
    fanout skips it, and the Viva webhook refuses it. The one path that
    was never covered is the one that serves the store: the tenant HTTP
    request itself.

    ``django_tenants.middleware.main.TenantMainMiddleware.get_tenant``
    resolves the host with a bare ``domain=hostname`` lookup — no
    ``is_active``, no ``suspended_at`` — and this project uses that
    class directly rather than a subclass. Measured in the MT lane: a
    tenant flipped to ``is_active=False`` still answered
    ``GET /api/v1/product/`` with **200**.

    So a merchant suspended for abuse or non-payment went dark on the
    storefront (whose SSR calls ``resolve`` first) while their API kept
    serving in full — catalogue reads, cart mutations, ORDER CREATION
    and payment links against their own live provider keys.
    Any client that does not go through the resolve path — the agent
    gateway with a warm config, a mobile client, an already-rendered
    session — transacted on a frozen store indefinitely.

    503 rather than resolve's 404: the domain is known and the condition
    is temporary, which is what 503 means. A 404 would also tell a
    suspended merchant's customers the store never existed.
    """

    #: Answered before tenant resolution, so they never reach this.
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tenant = getattr(connection, "tenant", None)
        if (
            tenant is not None
            and getattr(tenant, "schema_name", None) != get_public_schema_name()
            and getattr(tenant, "is_active", True) is False
        ):
            logger.warning(
                "Refused a request for suspended tenant %s (%s %s)",
                getattr(tenant, "schema_name", "?"),
                request.method,
                request.path,
            )
            return JsonResponse(
                {
                    "detail": _(
                        "This store is temporarily unavailable. Please "
                        "contact the store owner."
                    ),
                    "code": "store_unavailable",
                },
                status=503,
            )
        return self.get_response(request)


class CustomerAccountsMiddleware:
    """A store's customer identity: its own customers only, and none while its
    accounts are off (404).

    Every view of ``urls.CUSTOMER_IDENTITY_VIEWS`` (allauth's headless
    API and pages, the social callbacks, the store's OIDC provider and its
    metadata) is refused on a store with ``CUSTOMER_ACCOUNTS_ENABLED`` off,
    with the bare 404 an unknown route gets and the ``feature_gate:refused``
    log line of every other feature gate.

    One gate on the resolved view, rather than allauth's hooks: its
    adapter's ``is_open_for_signup`` closes sign-up only, and sign-in, code
    login, password reset, passkeys, MFA and the provider's flows would each
    need a hook of their own, with a flow a future allauth adds open by
    default. ``process_view`` runs after URL resolution and before any view,
    so it sees exactly the view about to answer, and none of these is a DRF
    view a permission class could reach. The platform host is not a store
    and is never gated (``tenant.customer_accounts``).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if view_func not in CUSTOMER_IDENTITY_VIEWS:
            return
        if not customer_accounts_on():
            log_refusal(
                request,
                type(self).__name__,
                IsCustomerAccountsEnabled.setting_key,
            )
            raise Http404
        # A store's account pages accept only its own customers. The platform
        # host's staff connect mounts the provider's views for staff.
        if membership.get_current_tenant() is not None and (
            auth_backends.is_platform_staff_session(request)
        ):
            _serve_as_visitor(request)


def _serve_as_visitor(request) -> None:
    """Answer *request* as signed out, leaving its session as it is: the
    admin stays signed in, and a customer signing in replaces the session
    (Django's ``login``)."""
    visitor = AnonymousUser()

    async def auser():
        return visitor

    request.user = visitor
    request.auser = auser


class TenantCookieDomainMiddleware:
    """Per-request session/CSRF cookie domains.

    ``SESSION_COOKIE_DOMAIN`` / ``CSRF_COOKIE_DOMAIN`` are process-wide
    settings pinned to the platform apex (``.webside.gr``) — with them,
    a tenant on its OWN domain can never complete the cross-subdomain
    cookie round-trip (``tenant.com`` ↔ ``api.tenant.com``). This
    middleware rewrites the ``Domain`` attribute of the session/CSRF
    ``Set-Cookie`` headers to the value derived from the request host:

        api.acme.com  → .acme.com
        www.acme.com  → .acme.com
        acme.com      → .acme.com

    Every non-public request host IS a ``TenantDomain`` row (that's how
    the schema resolved), so stripping a single well-known service
    label and dot-prefixing yields exactly the tenant's registrable
    scope — including nested setups like ``shop.webside.gr`` →
    ``.shop.webside.gr`` staying isolated from the platform apex.

    The PUBLIC schema needs this too. The platform console used to live
    under the platform apex (``platform.webside.gr``), where the static
    ``CSRF_COOKIE_DOMAIN=.webside.gr`` happened to match — so skipping
    public looked harmless. It is not: once the console moved to its own
    domain (``platform.grooveshop.space`` — the control plane must not
    sit under tenant #1's apex), Django kept stamping ``Domain=.webside
    .gr`` on the CSRF cookie, browsers discarded it as cross-domain, and
    admin login became impossible. Derive from the request host for
    public as well.

    Hosts with no dot are internal service names (``backend-service``)
    reached by in-cluster callers; a ``Domain`` attribute is meaningless
    there, so those keep the configured value.

    MIDDLEWARE placement: directly after ``TenantMainMiddleware`` — the
    response phase runs in reverse order, so this rewrites cookies
    AFTER Session/CSRF middleware have set them.
    """

    _STRIP_LABELS = ("api.", "www.")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        if not response.cookies:
            return response

        # Derive from the REQUEST HOST alone — deliberately not from
        # ``connection.tenant``. Cookie scope is a property of the host
        # the browser talked to, and the connection's tenant is not
        # reliable here: several code paths enter and exit
        # ``schema_context``/``tenant_context`` during the request, and
        # by the time the response phase unwinds ``connection.tenant``
        # may be a bare FakeTenant or None. Gating on it made this
        # middleware silently no-op on the platform console — the cookie
        # kept the settings default (``.webside.gr``) on a
        # grooveshop.space host, the browser dropped it as cross-domain,
        # and every admin POST answered 403.
        host = request.get_host().split(":")[0]
        # Internal service names carry no registrable domain.
        if "." not in host:
            return response
        for label in self._STRIP_LABELS:
            if host.startswith(label):
                host = host[len(label) :]
                break
        cookie_domain = f".{host}"

        rewrite_names = {
            settings.SESSION_COOKIE_NAME,
            settings.CSRF_COOKIE_NAME,
        }
        for name, morsel in response.cookies.items():
            if name in rewrite_names:
                morsel["domain"] = cookie_domain
        return response


class TenantAwareUserSessionsMiddleware:
    """Schema-correct replacement for allauth's ``UserSessionsMiddleware``.

    ``UserSession`` rows carry an FK to the user table of whatever
    schema the request runs in. Platform staff are PUBLIC-schema
    identities (``tenant.auth_backends.PlatformStaffBackend``): on a
    tenant host their pk does not exist in that tenant's user table, so
    the stock middleware's insert dies with a ForeignKeyViolation on
    every authenticated admin request (observed live on staging
    2026-08-19). Their session rows are therefore written to the public
    schema — where their user row lives. Customer sessions keep the
    stock per-tenant behavior.

    allauth's headless views track a session (``X-Session-Token``) themselves,
    inside the transaction each runs in (``urls._atomic``). That kept the
    session's row locked until the answer, so two sessions ending each other
    waited for each other for good. Its row is updated here, before the view,
    and allauth is told that it is done; a session it has no row for yet stays
    allauth's to add.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        session = getattr(request, "session", None)
        former = session and session.session_key
        # Read before ``public`` is bound below: that restores the session,
        # which may get a new key, and its row is in the store's schema.
        signed_in = user is not None and user.is_authenticated
        if signed_in and session is not None and session.session_key != former:
            # Before a page reads the person's sessions and gives this one
            # another key.
            signed_in = settle(session)
            if not signed_in:
                request.user = AnonymousUser()

        def track() -> None:
            usersessionkit.track_activity(
                request,
                user=user if signed_in else None,
                session=session,
            )

        if auth_backends.is_platform_staff_session(request):
            with tenant_utils.schema_context(get_public_schema_name()):
                track()
        else:
            track()
        session_token = headless_settings.TOKEN_STRATEGY.get_session_token(
            request
        )
        if session_token and self._track_app_session(request, session_token):
            request._allauth_usersessions_tracked = {session_token}
        return self.get_response(request)

    @staticmethod
    def _track_app_session(request, session_key: str) -> int:
        return UserSession.objects.filter(session_key=session_key).update(
            last_seen_at=timezone.now(),
            ip=get_account_adapter().get_client_ip(request),
            user_agent=request.headers.get("User-Agent", "")[
                :HTTP_USER_AGENT_MAX_LENGTH
            ],
        )


STAFF_CONNECT_URLCONF = "agent.urls_connect"


def is_staff_connect_host(hostname: str) -> bool:
    """True for the platform's staff connect host (``agent.staff_connect``)."""
    return bool(settings.STAFF_CONNECT_HOST) and (
        hostname == settings.STAFF_CONNECT_HOST
    )


class PlatformTenantMainMiddleware(TenantMainMiddleware):
    """django-tenants' host routing, plus the staff connect host.

    The connect host is the platform's (public schema) but serves only
    the staff issuer, through its own URLconf, instead of the platform
    host's ``tenant.urls_public``. It is named by a setting rather than a
    ``TenantDomain`` row: its URLconf is chosen by host, and a row would
    let the same host name be given to a store as well.
    """

    def get_tenant(self, domain_model, hostname):
        if is_staff_connect_host(hostname):
            return Tenant.objects.get(schema_name=get_public_schema_name())
        return super().get_tenant(domain_model, hostname)

    def process_request(self, request):
        response = super().process_request(request)
        if response is None and is_staff_connect_host(
            getattr(getattr(request, "tenant", None), "domain_url", "")
        ):
            request.urlconf = STAFF_CONNECT_URLCONF
            set_urlconf(STAFF_CONNECT_URLCONF)
        return response
