import re
from collections.abc import Callable, Iterator
from functools import wraps
from inspect import iscoroutinefunction, unwrap
from urllib.parse import urlsplit

from allauth.headless.base.response import UnauthorizedResponse
from allauth.headless.base.views import APIView as HeadlessView
from allauth.headless.internal import authkit
from allauth.headless.socialaccount.views import ProviderTokenView
from allauth.idp.oidc import views as oidc_views
from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.urls import URLPattern, URLResolver, include, path, re_path
from django.utils.translation import gettext_lazy as _
from django.views.static import serve as serve_media
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

import core.filters.camel_case_filters
import core.filters.camel_case_ordering  # noqa
from core.api.health_api import health_check, health_live
from core.api.settings_api import (
    get_public_settings,
    get_setting_by_key,
    list_settings,
)
from core.rosetta_views import DBBackedTranslationFormView
from core.views import (
    HomeView,
    ManageTOTPSvgView,
    device_flow_not_offered,
    robots_txt,
    set_language,
    upload_image,
)
from emails.webhooks import ResendWebhookView
from order.webhooks.viva.endpoint import viva_wallet_webhook
from releases.views import WhatsNewSummaryView
from user.code_resend import (
    StoreConfirmEmailVerificationCodePage,
    StoreConfirmReauthenticationCodePage,
    StoreManageEmailView,
    StoreResendEmailVerificationCodeView,
    StoreResendLoginCodeView,
    StoreResendReauthenticationCodeView,
)
from user.login_code import (
    StoreConfirmLoginCodePage,
    StoreConfirmLoginCodeView,
    StoreRequestLoginCodeView,
)
from user.passkey_signup import StoreSignupWebAuthnView
from user.phone_route import StoreManagePhoneView
from user.reauthentication_code import StoreConfirmReauthenticationCodeView
from user.signup_views import (
    SignupCodeView,
    StoreProviderSignupView,
    StoreProviderTokenView,
    StoreSignupView,
)

app_name = "core"

# ---------------------------------------------------------------------------
# URL surface is split into named groups so the two hosts can compose
# different subsets. django-tenants serves ``PUBLIC_SCHEMA_URLCONF``
# (``tenant.urls_public``) on the PUBLIC schema — i.e. only the platform
# control-plane host (``platform.grooveshop.space``) — and this
# ``ROOT_URLCONF`` on every tenant/storefront host.
#
# ``_storefront_*`` groups carry a store's catalogue, orders, customers,
# cart, loyalty and agent resources. They are mounted on the tenant host
# ONLY. The platform host composes ``public_shared_urlpatterns`` (below),
# which omits them, so the control plane never exposes a merchant's
# storefront API — even though it sits behind the platform's auth wall,
# defence in depth keeps store data structurally absent there rather than
# reachable-but-empty. Everything a tenant host serves is UNCHANGED: its
# ``urlpatterns`` is the shared groups + the storefront groups, in the
# same shape as before.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# A store's CUSTOMER identity: every route that signs a shopper up, in or
# out, manages their account's sign-in, or links the account to an AI
# agent. While a store has customer accounts off
# (``CUSTOMER_ACCOUNTS_ENABLED``) ``tenant.middleware.
# CustomerAccountsMiddleware`` answers 404 for every view mounted by these
# three groups (``CUSTOMER_IDENTITY_VIEWS``, below), so a route allauth adds
# in an upgrade is refused with them. Each group is spliced into the
# STOREFRONT host groups that follow: the platform host (the public schema)
# has none of the tables these routes read, and platform staff sign in at
# the platform admin's own login and ``tenant.staff_api``.
# ---------------------------------------------------------------------------

# allauth headless endpoints must be at the root (not inside i18n_patterns)
# so non-default locales don't get a /{lang}/_allauth/ prefix that the Nuxt
# proxy never sends.
_customer_identity_root_patterns = [
    # Ahead of allauth's include: a sign-in code goes only to an address
    # that may open the account, and signs in only while it still may
    # (``user.login_code``).
    path(
        "_allauth/app/v1/auth/code/request",
        StoreRequestLoginCodeView.as_api_view(client="app"),
        name="request_login_code",
    ),
    path(
        "_allauth/app/v1/auth/code/confirm",
        StoreConfirmLoginCodeView.as_api_view(client="app"),
        name="confirm_login_code",
    ),
    # A code sent again lives its full time (``user.code_resend``).
    path(
        "_allauth/app/v1/auth/code/resend",
        StoreResendLoginCodeView.as_api_view(client="app"),
        name="resend_login_code",
    ),
    path(
        "_allauth/app/v1/auth/email/verify/resend",
        StoreResendEmailVerificationCodeView.as_api_view(client="app"),
        name="resend_email_verification_code",
    ),
    path(
        "_allauth/app/v1/auth/reauthenticate/code/confirm",
        StoreConfirmReauthenticationCodeView.as_api_view(client="app"),
        name="confirm_reauthentication_code",
    ),
    path(
        "_allauth/app/v1/auth/reauthenticate/code/resend",
        StoreResendReauthenticationCodeView.as_api_view(client="app"),
        name="resend_reauthentication_code",
    ),
    path(
        "_allauth/app/v1/account/email",
        StoreManageEmailView.as_api_view(client="app"),
        name="manage_email",
    ),
    path(
        "_allauth/app/v1/account/phone",
        StoreManagePhoneView.as_api_view(client="app"),
        name="manage_phone",
    ),
    # A sign-up is kept until its code is entered (``user.kept_signup``).
    path(
        "_allauth/app/v1/auth/signup",
        StoreSignupView.as_api_view(client="app"),
        name="signup",
    ),
    path(
        "_allauth/app/v1/auth/provider/signup",
        StoreProviderSignupView.as_api_view(client="app"),
        name="provider_signup",
    ),
    path(
        "_allauth/app/v1/auth/provider/token",
        StoreProviderTokenView.as_api_view(client="app"),
        name="provider_token",
    ),
    path(
        "_allauth/app/v1/auth/email/verify",
        SignupCodeView.as_api_view(client="app"),
        name="verify_email",
    ),
    path(
        "_allauth/app/v1/auth/webauthn/signup",
        StoreSignupWebAuthnView.as_api_view(client="app"),
        name="signup_webauthn",
    ),
    path("_allauth/", include("allauth.headless.urls")),
    path(
        "_allauth/app/v1/account/authenticators/totp/svg",
        ManageTOTPSvgView.as_api_view(client="app"),
        name="manage_totp_svg",
    ),
]

# The store's OIDC identity provider (allauth.idp), which links the store's
# CUSTOMERS to an AI agent: /.well-known/openid-configuration + /identity/o/*
# (authorize, token, DCR, …). Root-mounted — OAuth clients (AI agents)
# construct these URLs from the issuer, never with a locale prefix. Store
# hosts only: on the public schema the same provider is the STAFF issuer,
# served by the staff connect host alone (``agent.urls_connect``), never
# the platform host.
_customer_identity_storefront_patterns = [
    # Ahead of allauth's include: the device flow is not offered.
    path("identity/o/device", device_flow_not_offered),
    path("identity/o/api/device/code", device_flow_not_offered),
    path("", include("allauth.idp.urls")),
    # RFC 8414 alias: plain-OAuth clients look for
    # /.well-known/oauth-authorization-server; serve the same metadata
    # document as the OIDC discovery endpoint.
    path(
        ".well-known/oauth-authorization-server",
        oidc_views.configuration,
        name="oauth_authorization_server_metadata",
    ),
]

# allauth's pages: the sign-in the IdP's authorize step sends a shopper to,
# and the social providers' callbacks. Locale-prefixed, store hosts only:
# they list the social providers, whose tables (``socialaccount_*``) exist
# in store schemas alone, so on the platform host (the public schema) the
# sign-in answered 500. Platform staff sign in at the platform admin's own
# login (``tenant.urls_public``), never through allauth's pages.
_customer_identity_i18n_patterns = [
    path(
        "accounts/login/code/confirm/",
        StoreConfirmLoginCodePage.as_view(),
        name="account_confirm_login_code",
    ),
    path(
        "accounts/confirm-email/",
        StoreConfirmEmailVerificationCodePage.as_view(),
        name="account_email_verification_sent",
    ),
    path(
        "accounts/reauthenticate/code/confirm/",
        StoreConfirmReauthenticationCodePage.as_view(),
        name="account_confirm_reauthentication_code",
    ),
    path("accounts/", include("allauth.urls")),
]


def _views(patterns) -> Iterator:
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _views(pattern.url_patterns)
        elif isinstance(pattern, URLPattern):
            yield pattern.callback


def _waits_on_a_provider(callback) -> bool:
    """allauth's provider pages (``allauth.socialaccount.providers``: the
    redirect to a provider and its callback) and the headless provider
    token view, which call the provider over the network."""
    view = unwrap(callback)
    view_class = getattr(view, "view_class", None)
    return view.__module__.startswith("allauth.socialaccount.providers.") or (
        view_class is not None and issubclass(view_class, ProviderTokenView)
    )


def _is_headless(callback) -> bool:
    view_class = getattr(unwrap(callback), "view_class", None)
    return view_class is not None and issubclass(view_class, HeadlessView)


def _gives_the_session_back(view: Callable) -> Callable:
    """A headless *view* that fails leaves the request with the browser's own
    session. allauth puts the app's in its place while the view runs, saves it
    last, and puts the browser's back after that: a save that fails would leave
    the app's to Django's middleware, which saves it and sets it as a cookie.

    A save that finds no row (``UpdateError``, ``core.session_store``) means
    that another request ended the session meanwhile: the answer is the 410
    that its next request gets. Any other fault goes on as it is."""

    @wraps(view)
    def answer(request, *args, **kwargs):
        browser_session = request.session
        try:
            return view(request, *args, **kwargs)
        except Exception as error:
            request.session = browser_session
            authkit.purge_request_user_cache(request)
            if isinstance(error, UpdateError):
                return UnauthorizedResponse(request, status=410)
            raise

    return answer


def _atomic(patterns: list) -> None:
    """Run every view under *patterns* in one transaction.

    allauth saves as it goes (an address marked verified, a primary
    address and the account's email moved, a password set) and only then
    sends its signals, whose receivers decide what the account keeps
    (``user.services.mailbox_proof``). ``ATOMIC_REQUESTS`` is off, so
    without this a receiver that fails, or a process killed after
    allauth's save, leaves an address proven with its handover undone.
    In one transaction the request's writes stand or fall together, and
    allauth's mail, queued after the commit (``user.adapter``), goes
    out only for a request that committed.

    The views that wait on a provider stay out: a transaction open while
    the provider answers would be ended by the database's
    ``idle_in_transaction_session_timeout``. They prove no address (a
    provider's sign-in into an unproven address asks for its code, in a
    request of its own), a proof outside a transaction is refused and
    its address set back to unverified
    (``mailbox_proof.on_address_verified``), and a provider's signup
    claims in a transaction of its own once the provider has answered
    (``user.adapter.SocialAccountAdapter.save_user``).
    ``transaction.atomic`` wraps sync views only, so an async view
    refuses to start."""
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            _atomic(pattern.url_patterns)
        elif isinstance(pattern, URLPattern):
            callback = pattern.callback
            if not _waits_on_a_provider(callback):
                if iscoroutinefunction(callback):
                    raise ImproperlyConfigured(
                        f"{pattern.lookup_str} is async: a customer identity "
                        "view must be sync to run in one transaction"
                    )
                callback = transaction.atomic(callback)
            if _is_headless(callback):
                callback = _gives_the_session_back(callback)
            pattern.callback = callback


_atomic(
    _customer_identity_root_patterns
    + _customer_identity_storefront_patterns
    + _customer_identity_i18n_patterns
)

#: Every view of a store's customer identity, as ``resolve`` returns it.
CUSTOMER_IDENTITY_VIEWS = frozenset(
    _views(
        _customer_identity_root_patterns
        + _customer_identity_storefront_patterns
        + _customer_identity_i18n_patterns
    )
)

# Root-mounted (outside i18n_patterns), served on BOTH hosts: locale
# machinery, payment/shipping webhook receivers (POST-only, no data
# exposure; the sender targets whichever host the webhook was registered
# with, so the receiver stays available on both).
_root_shared_patterns = [
    path("robots.txt", robots_txt, name="robots-txt"),
    path("i18n/setlang/", set_language, name="set_language"),
    path("stripe/", include("djstripe.urls", namespace="djstripe")),
    path(
        "viva-wallet/webhook/",
        viva_wallet_webhook,
        name="viva-wallet-webhook",
    ),
    path("", include("shipping.webhook_urls")),
    path(
        "resend/webhook/",
        ResendWebhookView.as_view(),
        name="resend-webhook",
    ),
]

# Root-mounted, STOREFRONT only: agent-facing scoped resources (a store's
# orders/loyalty for an authenticated AI agent), allauth's headless API
# (its sessions, authenticators and providers are store-schema tables, so
# on the platform host's public schema it answered 500) and the IdP.
# Outside i18n_patterns for the same reason as the IdP endpoints.
_root_storefront_patterns = [
    path("api/v1/", include("agent.urls")),
    *_customer_identity_root_patterns,
    *_customer_identity_storefront_patterns,
]

# Locale-prefixed, served on BOTH hosts: editor infra (unfold, rosetta and
# the image upload the admin's rich-text editor posts to) and shared
# reference/control-plane data (country/region, tenant resolve +
# memberships, health, settings, schema).
_shared_i18n_patterns = [
    path("", HomeView.as_view(), name="home"),
    path("upload_image", upload_image, name="upload_image"),
    # Our DBBackedTranslationFormView overrides the same URL that rosetta.urls
    # registers for the translation form; Django resolves the first match
    # so this override takes priority over the default `TranslationFormView`.
    path(
        "rosetta/files/<str:po_filter>/<str:lang_id>/<int:idx>/",
        DBBackedTranslationFormView.as_view(),
        name="rosetta-form",
    ),
    path("rosetta/", include("rosetta.urls")),
    path("api/v1/", include("country.urls")),
    path("api/v1/", include("region.urls")),
    path("api/v1/", include("releases.urls")),
    path("api/v1/", include("tenant.urls")),
    path("api/v1/health", health_check, name="api-health"),
    path("api/v1/health/live", health_live, name="api-health-live"),
    path("api/v1/settings", list_settings, name="api-settings-list"),
    path("api/v1/settings/get", get_setting_by_key, name="api-settings-get"),
    path(
        "api/v1/settings/public",
        get_public_settings,
        name="api-settings-public",
    ),
    path("api/v1/schema", SpectacularAPIView.as_view(), name="schema"),
    path(
        "api/v1/schema/swagger-ui",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "api/v1/schema/redoc",
        SpectacularRedocView.as_view(url_name="schema"),
        name="redoc",
    ),
]

# Locale-prefixed, STOREFRONT only: the merchant admin, which reads
# TENANT_APPS data. It is absent from ``public_shared_urlpatterns`` on
# purpose: those tables do not exist in the public schema.
_storefront_admin_i18n_patterns = [
    # The STORE admin, and storefront-only. It used to sit in
    # ``_shared_i18n_patterns``, which put it on the platform host as
    # well — and ``src/tenant/urls_public.py`` shadows only the UNPREFIXED
    # ``admin/`` with the control-plane site. So on the platform host
    # ``/admin/login/`` reached ``PlatformAdminSite`` (superuser only)
    # while ``/en/admin/login/`` reached ``MyAdminSite``, whose
    # ``has_permission`` admits any ``is_staff`` platform identity.
    # Verified with ``resolve(..., urlconf="tenant.urls_public")``:
    #
    #   /admin/login/     -> site=PlatformAdminSite
    #   /en/admin/login/  -> site=MyAdminSite
    #   /en/admin/clear-cache/ -> MyAdminSite.clear_cache_view
    #
    # A store owner could open the cache page there and purge globally:
    # on the public schema ``_current_tenant_host()`` is None, so the
    # Nuxt purge goes out with no host and flushes every store's SSR
    # cache. The platform host now serves ``platform_admin_site`` and
    # nothing else.
    path(_("admin/"), admin.site.urls),
]

# Locale-prefixed, STOREFRONT only: the merchant storefront/commerce API.
_storefront_i18n_patterns = [
    path("api/v1/", include("product.urls")),
    path("api/v1/", include("order.urls")),
    path("api/v1/", include("user.urls")),
    path("api/v1/", include("emails.urls")),
    path("api/v1/", include("search.urls")),
    path("api/v1/", include("blog.urls")),
    path("api/v1/", include("tag.urls")),
    path("api/v1/", include("pay_way.urls")),
    path("api/v1/", include("recommendation.urls")),
    path("api/v1/", include("shipping.urls")),
    path("api/v1/", include("cart.urls")),
    path("api/v1/", include("meta_capi.urls")),
    path("api/v1/", include("notification.urls")),
    path("api/v1/", include("contact.urls")),
    path("api/v1/", include("loyalty.urls")),
    path("api/v1/", include("giftcard.urls")),
    path("api/v1/", include("b2b.urls")),
    path("api/v1/", include("page_config.urls")),
    path("api/v1/", include("texts.urls")),
    path("api/v1/", include("redirects.urls")),
    path("api/v1/", include("builder.urls")),
    path("api/v1/", include("forms.urls")),
    path(
        "api/v1/whats-new/summary",
        WhatsNewSummaryView.as_view(),
        name="whats-new-summary",
    ),
    path("api/v1/", include("promotion.urls")),
]

# Platform control-plane host (PUBLIC schema) surface, minus the
# platform-only admin/staff endpoints that ``tenant.urls_public`` prepends.
# Consumed there via ``from urls import public_shared_urlpatterns``.
public_shared_urlpatterns = _root_shared_patterns + i18n_patterns(
    *_shared_i18n_patterns,
    prefix_default_language=False,
)

# Tenant/storefront host (ROOT_URLCONF): shared groups + storefront groups.
urlpatterns = (
    _root_shared_patterns
    + _root_storefront_patterns
    + i18n_patterns(
        *_storefront_admin_i18n_patterns,
        *_customer_identity_i18n_patterns,
        *_shared_i18n_patterns,
        *_storefront_i18n_patterns,
        prefix_default_language=False,
    )
)

if bool(settings.ENABLE_DEBUG_TOOLBAR):
    # No import guard: under the same flag, ``settings.application`` does an
    # unconditional ``INSTALLED_APPS += ["debug_toolbar"]``, so a missing
    # package raises during ``apps.populate()`` — long before this module
    # is imported. The guard that stood here could not fire, and its
    # warning claimed settings.py "should already have warned the user",
    # which the settings package does not do.
    import debug_toolbar

    urlpatterns += [
        path("__debug__/", include(debug_toolbar.urls)),
    ]

if bool(settings.DEBUG) or settings.SYSTEM_ENV in ["dev", "ci"]:
    # ``MEDIA_URL`` is absolute in every environment (so DRF
    # ``ImageField`` serialises to a full URL the Zod 4 schema
    # accepts), but Django's ``static()`` helper no-ops when the
    # prefix has a netloc — it would refuse to route ``/media/<path>``
    # if we passed the full URL. Strip down to just the path portion
    # so the dev media-serve view still mounts.
    _media_path = urlsplit(settings.MEDIA_URL).path or settings.MEDIA_URL
    # Never a dot-segment path, mirroring the production static server
    # (``location ~ /\. { deny all; }``): nothing under a dot-directory or
    # dotfile is ever served.
    urlpatterns += [
        re_path(
            rf"^{re.escape(_media_path.lstrip('/'))}(?!(?:.*/)?\.)(?P<path>.*)$",
            serve_media,
            {"document_root": settings.MEDIA_ROOT},
        ),
    ]

    urlpatterns += staticfiles_urlpatterns()
