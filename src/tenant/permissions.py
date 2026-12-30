"""Tenant-scoped feature-flag permission classes.

These permission classes gate entire endpoint groups behind plan-level
feature flags stored on the ``Tenant`` model. They are *plan-level*
controls — an operator may independently enable/disable feature behaviour
at runtime via ``extra_settings`` (e.g. ``LOYALTY_ENABLED``), but the
tenant flag is the outer gate: if the plan does not include the feature,
the endpoint must be invisible regardless of extra_settings.

Design choices
--------------
* Returns 404 (``NotFound``), not 403. A 403 leaks that the endpoint
  exists; 404 makes a disabled feature indistinguishable from a route
  that was never registered. This is important for plan-level hiding.
* Public-schema requests (``connection.tenant`` is None) are never
  gated — those are platform-operator calls that must always succeed.
* Does *not* bypass authentication: when chained with
  ``IsAuthenticated`` / ``IsAuthenticatedOrReadOnly`` / ``IsAdminUser``
  the auth check fires first (DRF evaluates permissions left-to-right),
  so a disabled-feature 404 only reaches authenticated callers. For
  anonymous endpoints (blog, tiers) the feature gate fires for
  everyone.

Extra-settings vs. Tenant flags
---------------------------------
The ``extra_settings`` flags (e.g. ``LOYALTY_ENABLED``) are operational
levers — a staff user can flip them at runtime inside the plan they have.
The Tenant model flags (``loyalty_enabled``, ``blog_enabled``) are
plan-level gates — they indicate whether the plan the tenant subscribed
to includes the feature at all. Both must be True for a feature to be
fully accessible.
"""

from __future__ import annotations

import logging
from typing import NoReturn

from django.utils.crypto import salted_hmac
from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission

from core import store_settings
from core.client_ip import (
    client_ip_or_peer,
    rate_limit_network,
    request_came_through_edge,
)
from tenant import membership

# internal imports the tenant models, and they import this module's gates
# while they load.
lazy from tenant.internal import is_gateway_caller, is_storefront_caller

logger = logging.getLogger(__name__)

#: The message of every refusal, fixed so a log query can match it
#: exactly (the ``GrooveShopFeatureGateRefused`` alert in
#: grooveshop-infrastructure does).
REFUSED_MESSAGE = "feature_gate:refused"
#: Keys the hash a refusal names its client by.
_CLIENT_HASH_SALT = "tenant.permissions.refused-client"


def refuse(request, gate: BasePermission, switch: str) -> NoReturn:
    """Answer 404 for a switched-off feature, and say so in the log.

    The response stays a bare 404, indistinguishable from a route that
    was never registered. The log line is the one place that tells the
    two apart: a client that keeps calling a route its store does not
    serve (a storefront or gateway release that predates the switch)
    looks like any other 404 in the access log, and on 2026-10-13 that
    is how a store's search broke with nothing flagging it.
    """
    log_refusal(request, type(gate).__name__, switch)
    raise NotFound()


def _verified_caller(request) -> str:
    """Which of our own clients provably sent *request*."""
    if is_gateway_caller(request):
        return "gateway"
    if is_storefront_caller(request):
        return "storefront"
    return "unverified"


def _client_hash(request) -> str:
    """The client of *request*, as a value that can be counted and not
    read back."""
    return salted_hmac(
        _CLIENT_HASH_SALT,
        rate_limit_network(client_ip_or_peer(request)),
        algorithm="sha256",
    ).hexdigest()[:16]


def log_refusal(request, gate: str, switch: str) -> None:
    """The log line of a refusal, for a gate that answers its 404 outside
    DRF (``tenant.middleware.CustomerAccountsMiddleware``).

    Besides what was refused it says who called, as far as this API can
    verify it, so a client we ship is told apart from a scanner:

    * ``caller``: ``gateway`` or ``storefront`` for a request carrying that
      client's secret, else ``unverified``. The storefront's server sends
      its own on every call, so ``storefront`` means the call came through
      our server, not that a page of ours made it: a visitor or a script
      calling a route the server forwards is ``storefront`` too.
    * ``edge``: ``true`` when the request carried the proof that it came
      through our Cloudflare. ``false`` means no proof reached Django, not
      that the call came from inside the cluster: a storefront route cached
      without ``varies`` drops the visitor's headers, another Cloudflare
      zone carries no proof, and staging holds no ``ORIGIN_VERIFY_SECRET``,
      so it is always ``false`` there.
    * ``client_hash``: a keyed hash of ``client_ip_or_peer`` (an IPv6
      address by its /64), to count distinct clients by. Never the address.
      Without the proof it is the peer Traefik saw or the calling pod: on
      staging one visitor through two Cloudflare nodes has two hashes.
    """
    match = getattr(request, "resolver_match", None)
    route = match.route if match is not None else ""
    logger.info(
        REFUSED_MESSAGE,
        extra={
            "fields": {
                "gate": gate,
                "switch": switch,
                "route": route,
                "method": request.method,
                "caller": _verified_caller(request),
                "edge": request_came_through_edge(request),
                "client_hash": _client_hash(request),
            }
        },
    )


class IsTenantFeatureEnabled(BasePermission):
    """Base permission that gates a feature behind a Tenant flag.

    Subclasses MUST set ``feature_flag`` to the name of a BooleanField
    on ``Tenant`` (e.g. ``"loyalty_enabled"``). The class should not be
    used directly on viewsets — use the concrete subclasses below.

    Raises ``NotFound`` (HTTP 404) when the feature is disabled so that
    the endpoint is indistinguishable from a non-existent route. This
    hides plan tier information from potential enumerators.
    """

    feature_flag: str = ""
    #: A gate never asks who the caller is.
    admits_anonymous = True

    def has_permission(self, request, view) -> bool:
        # get_current_tenant() — not connection.tenant — because the
        # latter is the PUBLIC Tenant row on the platform host once
        # bootstrap_platform has provisioned one, not None. The early
        # return below then never fired, and that row carries
        # loyalty_enabled=False by default, so every loyalty endpoint
        # 404'd on the control-plane host. The helper returns None for
        # the public schema, which is what "no tenant to gate on" means.
        tenant = membership.get_current_tenant()
        if tenant is None:
            # Public schema — platform operator, never gated.
            return True
        enabled = bool(getattr(tenant, self.feature_flag, True))
        if not enabled:
            refuse(request, self, self.feature_flag)
        return True


class IsLoyaltyEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's loyalty plan flag is off."""

    feature_flag = "loyalty_enabled"


class IsBlogEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's blog plan flag is off."""

    feature_flag = "blog_enabled"


class IsPromotionsEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's promotions plan flag is off."""

    feature_flag = "promotions_enabled"


class IsGiftCardsEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's gift-cards plan flag is off."""

    feature_flag = "gift_cards_enabled"


class IsB2BEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's B2B plan flag is off."""

    feature_flag = "b2b_enabled"


class IsRecommendationsEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's recommendations plan flag
    is off. The runtime half is ``IsRecommendationsRuntimeEnabled``."""

    feature_flag = "recommendations_enabled"


class IsAgentCommerceEnabled(IsTenantFeatureEnabled):
    """Deny access with 404 when the tenant's agent-commerce plan flag
    is off. The gateway enforces the folded TenantConfig value for its
    own routes; this is the belt-and-braces server-side gate for the
    ``/api/v1/agent/*`` resources the gateway calls."""

    feature_flag = "agent_commerce_enabled"


class IsSettingEnabled(BasePermission):
    """Base permission that gates a feature behind an extra-setting.

    The merchant-tier twin of ``IsTenantFeatureEnabled``: subclasses
    set ``setting_key`` to a boolean extra-setting the STORE OWNER
    edits at runtime (no plan/billing dimension). Same 404 semantics —
    a disabled feature is indistinguishable from a missing route.

    The setting is read from the ACTIVE schema and falls back to its
    declared value in ``settings.EXTRA_SETTINGS_DEFAULTS``, so whether a
    gate fails open or closed is decided there, once. The public/control
    plane resolves the public schema's rows the same way.
    """

    setting_key: str = ""
    #: A gate never asks who the caller is.
    admits_anonymous = True

    def has_permission(self, request, view) -> bool:
        # drf-spectacular introspects endpoints through mocked views
        # (swagger_fake_view) and calls check_permissions on each one.
        # A runtime feature gate must not decide schema membership —
        # the OpenAPI contract is generated from local dev and cannot
        # vary by merchant toggle — nor touch the DB during generation
        # (the schema tests deliberately run without DB access).
        if getattr(view, "swagger_fake_view", False):
            return True
        if not bool(store_settings.store_setting(self.setting_key)):
            refuse(request, self, self.setting_key)
        return True


class IsWebPushEnabled(IsSettingEnabled):
    setting_key = "WEB_PUSH_ENABLED"


class IsProductReviewsEnabled(IsSettingEnabled):
    """404 when the merchant has turned product reviews off."""

    setting_key = "PRODUCT_REVIEWS_ENABLED"


class IsAccountReviewsEnabled(IsSettingEnabled):
    """404 when the merchant has hidden the "My reviews" account page.

    A store preference stacked UNDER ``IsProductReviewsEnabled``: with
    reviews off the shopper's own reviews are gone too, and this switch
    can additionally hide just the account page.
    """

    setting_key = "ACCOUNT_REVIEWS_ENABLED"


class IsBlogCommentsEnabled(IsSettingEnabled):
    """404 when the merchant has turned blog comments off."""

    setting_key = "BLOG_COMMENTS_ENABLED"


class IsFavouritesEnabled(IsSettingEnabled):
    """404 when the merchant has turned favourites/wishlist off."""

    setting_key = "FAVOURITES_ENABLED"


class IsNewsletterEnabled(IsSettingEnabled):
    """404 when the merchant has turned newsletter subscriptions off."""

    setting_key = "NEWSLETTER_ENABLED"


class IsFeedbackEnabled(IsSettingEnabled):
    """404 when the merchant has turned the feedback form off."""

    setting_key = "FEEDBACK_ENABLED"


class IsContactAttachmentsEnabled(IsSettingEnabled):
    """404 when the store does not accept contact-form attachments.

    Fails CLOSED (declared ``False``): this is the platform's only
    anonymous upload endpoint, so a store that has never thought about
    it must not be hosting one — including on the public/control plane,
    where the fail-open gates deliberately let everything through.
    """

    setting_key = "CONTACT_ATTACHMENTS_ENABLED"


class IsProductAlertsEnabled(IsSettingEnabled):
    """404 when the merchant has turned product alerts off."""

    setting_key = "PRODUCT_ALERTS_ENABLED"


class IsPriceHistoryEnabled(IsSettingEnabled):
    """404 when the merchant has turned the product price history off."""

    setting_key = "PRICE_HISTORY_ENABLED"


class IsCatalogueEnabled(IsSettingEnabled):
    """404 when the store does not publish its product catalogue."""

    setting_key = "CATALOGUE_ENABLED"


class IsCartEnabled(IsSettingEnabled):
    """404 when the store does not take orders."""

    setting_key = "CART_ENABLED"


class IsCustomerAccountsEnabled(IsSettingEnabled):
    """404 when the store has no customer accounts.

    The DRF half of the switch, on the routes that act for a linked
    shopper (``agent.views.AgentAPIView``) and, through ``STORE_FEATURES``,
    on every feature that needs an account. The identity routes (allauth,
    the store's OIDC provider) are refused by
    ``tenant.middleware.CustomerAccountsMiddleware`` and a sign-in a
    shopper already holds by ``tenant.customer_accounts``. Fails OPEN
    (declared ``True``): every store had accounts before the switch.
    """

    setting_key = "CUSTOMER_ACCOUNTS_ENABLED"


class IsAgentCommerceRuntimeEnabled(IsSettingEnabled):
    """404 when the merchant has turned agent commerce off at runtime."""

    setting_key = "AGENT_COMMERCE_ENABLED"


class IsChatWidgetEnabled(IsSettingEnabled):
    """404 when the merchant has hidden the shopping-assistant widget.

    The merchant tier of the ``chat_widget`` feature; the plan tier and
    the agent-commerce runtime tier it sits under are
    ``IsAgentCommerceEnabled`` and ``IsAgentCommerceRuntimeEnabled``.
    """

    setting_key = "CHAT_WIDGET_ENABLED"


class IsStaffAiAccessEnabled(IsSettingEnabled):
    """404 when the store has not let its team connect an AI app.

    Fails CLOSED (declared ``False``): a store's customer data goes to an
    AI provider only once the store has chosen it, so a settings hiccup
    must not open the store-admin surface (``src/agent/staff_views.py``).
    """

    setting_key = "STAFF_AI_ACCESS_ENABLED"


class IsB2BWholesaleEnabled(IsSettingEnabled):
    """404 when the merchant has not turned the wholesale program on.

    Fails CLOSED (declared ``False``) — a commercial feature must not
    leak on a settings hiccup, matching the promotions/gift-cards
    posture rather than the chrome-feature fail-open default.
    """

    setting_key = "B2B_WHOLESALE_ENABLED"


class IsB2BInvoicingEnabled(IsSettingEnabled):
    """Whether checkout offers an invoice instead of a receipt.

    Not a route gate: there is no endpoint of its own to 404. Checkout
    (``order.checkout.billing.billing_fields``) refuses
    ``document_type=INVOICE`` through ``feature_on``
    when this is off, and the storefront hides the toggle from the
    ``b2b_invoicing`` feature. No plan flag: invoicing is available on
    every plan, unlike the wholesale program (``IsB2BEnabled``).
    """

    setting_key = "B2B_INVOICING_ENABLED"


class IsLoyaltyRuntimeEnabled(IsSettingEnabled):
    """404 when the merchant has switched loyalty off at runtime.

    The merchant tier of the loyalty gate; ``IsLoyaltyEnabled`` above is
    the plan tier. Stacked on the PUBLIC tier listing for the same
    reason as the promotions listing: ``/loyalty-program`` is a
    crawlable marketing page, and a store that turned the programme off
    must stop advertising its tiers, not just hide the account widgets.

    Fails CLOSED like the other commercial gates.
    """

    setting_key = "LOYALTY_ENABLED"


class IsPromotionsRuntimeEnabled(IsSettingEnabled):
    """404 when the merchant has switched promotions off at runtime.

    The merchant tier of the promotions gate; ``IsPromotionsEnabled``
    above is the plan tier. Stacked on the PUBLIC offers listing so a
    store that turned promotions off does not keep advertising its
    offers on a crawlable page — the storefront's coupon input already
    requires both tiers (``Checkout/CouponInput.vue``), and a listing
    that outlived the toggle would be a worse leak than an input,
    because it is indexable.

    Fails CLOSED like the other commercial gates.
    """

    setting_key = "PROMOTIONS_ENABLED"


class IsGiftCardsRuntimeEnabled(IsSettingEnabled):
    """404 when the merchant has switched gift cards off at runtime.

    The merchant tier of the gift-cards gate; ``IsGiftCardsEnabled``
    above is the plan tier. Fails CLOSED like the other commercial
    gates, matching ``GiftCardService.is_enabled``.
    """

    setting_key = "GIFT_CARDS_ENABLED"


class IsRecommendationsRuntimeEnabled(IsSettingEnabled):
    """404 when the merchant has switched product suggestions off.

    The merchant tier of the recommendations gate;
    ``IsRecommendationsEnabled`` above is the plan tier. Fails CLOSED
    like the other commercial gates.
    """

    setting_key = "PRODUCT_SUGGESTIONS_ENABLED"
