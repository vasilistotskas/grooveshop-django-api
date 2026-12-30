"""Whether each optional store feature is on for a store, in one place.

A feature is on when its plan flag on ``Tenant`` (if it has one) and every
store setting it needs are on. The table names the same permission classes
that answer 404 for the feature, so what ``TenantConfig.features`` tells a
client can never disagree with what the API serves, and no client has to
combine the two tiers, or copy the settings' defaults, itself.

Store preferences ride beside them in ``TenantConfig.preferences``: a
store's switches that the API does not refuse on, so a client still learns
each one's state from the tenant payload instead of a settings read that
can fail (``docs/store-features.md``).
"""

from __future__ import annotations

from dataclasses import dataclass

from django import db
from django_tenants.utils import get_public_schema_name, schema_context
from rest_framework.permissions import BasePermission

from core import store_settings
from tenant import membership
from tenant.permissions import (
    IsAccountReviewsEnabled,
    IsAgentCommerceEnabled,
    IsAgentCommerceRuntimeEnabled,
    IsB2BEnabled,
    IsB2BInvoicingEnabled,
    IsB2BWholesaleEnabled,
    IsBlogCommentsEnabled,
    IsBlogEnabled,
    IsCartEnabled,
    IsCatalogueEnabled,
    IsChatWidgetEnabled,
    IsContactAttachmentsEnabled,
    IsCustomerAccountsEnabled,
    IsFavouritesEnabled,
    IsFeedbackEnabled,
    IsGiftCardsEnabled,
    IsGiftCardsRuntimeEnabled,
    IsLoyaltyEnabled,
    IsLoyaltyRuntimeEnabled,
    IsNewsletterEnabled,
    IsPriceHistoryEnabled,
    IsProductAlertsEnabled,
    IsProductReviewsEnabled,
    IsPromotionsEnabled,
    IsPromotionsRuntimeEnabled,
    IsRecommendationsEnabled,
    IsRecommendationsRuntimeEnabled,
    IsSettingEnabled,
    IsStaffAiAccessEnabled,
    IsTenantFeatureEnabled,
    IsWebPushEnabled,
)
lazy from cart import reminder_switch
lazy from giftcard.enum import GiftCardPurchaseStatus
lazy from giftcard.models import GiftCardPurchase


@dataclass(frozen=True)
class StoreFeature:
    """A feature's plan flag (``None`` when the plan does not gate it) and
    the store settings it needs, all of them on."""

    plan: type[IsTenantFeatureEnabled] | None
    settings: tuple[type[IsSettingEnabled], ...] = ()


STORE_FEATURES: dict[str, StoreFeature] = {
    # Sign-in, sign-up and the account itself. What is written by a shopper
    # under their name (reviews, comments), kept for them (favourites,
    # points) or priced for them (wholesale) needs an account, so each of
    # those lists this switch first.
    "customer_accounts": StoreFeature(None, (IsCustomerAccountsEnabled,)),
    "blog": StoreFeature(IsBlogEnabled),
    "blog_comments": StoreFeature(
        IsBlogEnabled, (IsCustomerAccountsEnabled, IsBlogCommentsEnabled)
    ),
    "web_push": StoreFeature(
        None, (IsCustomerAccountsEnabled, IsWebPushEnabled)
    ),
    "product_reviews": StoreFeature(
        None, (IsCustomerAccountsEnabled, IsProductReviewsEnabled)
    ),
    "account_reviews": StoreFeature(
        None,
        (
            IsCustomerAccountsEnabled,
            IsProductReviewsEnabled,
            IsAccountReviewsEnabled,
        ),
    ),
    # Saved products, alerts, gift cards and suggestions only exist with the
    # catalogue they point at, so each lists it.
    "favourites": StoreFeature(
        None,
        (IsCustomerAccountsEnabled, IsCatalogueEnabled, IsFavouritesEnabled),
    ),
    "newsletter": StoreFeature(None, (IsNewsletterEnabled,)),
    "feedback": StoreFeature(None, (IsFeedbackEnabled,)),
    "loyalty": StoreFeature(
        IsLoyaltyEnabled, (IsCustomerAccountsEnabled, IsLoyaltyRuntimeEnabled)
    ),
    "promotions": StoreFeature(
        IsPromotionsEnabled, (IsPromotionsRuntimeEnabled,)
    ),
    "gift_cards": StoreFeature(
        IsGiftCardsEnabled, (IsCatalogueEnabled, IsGiftCardsRuntimeEnabled)
    ),
    "wholesale": StoreFeature(
        IsB2BEnabled, (IsCustomerAccountsEnabled, IsB2BWholesaleEnabled)
    ),
    "product_suggestions": StoreFeature(
        IsRecommendationsEnabled,
        (IsCatalogueEnabled, IsRecommendationsRuntimeEnabled),
    ),
    "b2b_invoicing": StoreFeature(None, (IsB2BInvoicingEnabled,)),
    "product_alerts": StoreFeature(
        None, (IsCatalogueEnabled, IsProductAlertsEnabled)
    ),
    "price_history": StoreFeature(None, (IsPriceHistoryEnabled,)),
    "contact_attachments": StoreFeature(None, (IsContactAttachmentsEnabled,)),
    # The widget talks to the agent gateway's chat, which only serves a
    # store whose agent commerce is on at both tiers.
    "chat_widget": StoreFeature(
        IsAgentCommerceEnabled,
        (IsAgentCommerceRuntimeEnabled, IsChatWidgetEnabled),
    ),
    # The store's team reading the store from their own AI app
    # (/mcp/admin): the store decides whether its customers' data may go to
    # an AI provider at all.
    "staff_ai_access": StoreFeature(None, (IsStaffAiAccessEnabled,)),
    "catalogue": StoreFeature(None, (IsCatalogueEnabled,)),
    # Nothing can be put in a cart from a catalogue that is not served.
    "cart": StoreFeature(None, (IsCatalogueEnabled, IsCartEnabled)),
}


#: Preference name (its key in ``TenantConfig.preferences``) → the store
#: setting that holds it. Class (b) presentation preferences.
STORE_PREFERENCES: dict[str, str] = {
    "mobile_bottom_nav": "MOBILE_BOTTOM_NAV_ENABLED",
    "sticky_add_to_cart": "STICKY_ADD_TO_CART_ENABLED",
    "cart_drawer_suggestions": "CART_DRAWER_SUGGESTIONS_ENABLED",
    "recently_viewed": "RECENTLY_VIEWED_ENABLED",
    "product_assurances": "PRODUCT_ASSURANCES_ENABLED",
    "demo_account": "DEMO_ACCOUNT_ENABLED",
    "external_links_new_tab": "EXTERNAL_LINKS_NEW_TAB_ENABLED",
    "blog_faq_first_open": "BLOG_FAQ_FIRST_OPEN_ENABLED",
    "blog_reading_aids": "BLOG_READING_AIDS_ENABLED",
    "blog_listen": "BLOG_LISTEN_ENABLED",
    "news_sitemap": "NEWS_SITEMAP_ENABLED",
}

#: The preference no one setting holds: whether the store reminds a shopper
#: who leaves the checkout (``cart.reminder_switch.reminders_are_sent``), so
#: the checkout offers a guest the reminder only where one is sent.
CHECKOUT_REMINDERS = "checkout_reminders"


def feature_gates(name: str) -> tuple[type[BasePermission], ...]:
    """The permission classes that answer 404 while ``name`` is off: its
    plan flag's, then each setting's, in the table's order.

    A view gates a feature through this rather than naming the classes,
    so a dependency added to the feature's row (``customer_accounts``
    under favourites) is refused on every route serving it, and each
    refusal still logs the switch that caused it.
    """
    feature = STORE_FEATURES[name]
    plan = () if feature.plan is None else (feature.plan,)
    return (*plan, *feature.settings)


def feature_setting_gates() -> tuple[type[IsSettingEnabled], ...]:
    """Every store-setting gate some feature depends on, once each."""
    return tuple(
        dict.fromkeys(
            gate
            for feature in STORE_FEATURES.values()
            for gate in feature.settings
        )
    )


def feature_plan_flags() -> tuple[str, ...]:
    """Every plan flag on ``Tenant`` some feature depends on, once each."""
    return tuple(
        dict.fromkeys(
            feature.plan.feature_flag
            for feature in STORE_FEATURES.values()
            if feature.plan is not None
        )
    )


def feature_setting_keys() -> frozenset[str]:
    """Every store setting some feature depends on."""
    return frozenset(gate.setting_key for gate in feature_setting_gates())


def preference_setting_keys() -> frozenset[str]:
    """Every switch setting behind a preference."""
    return frozenset(STORE_PREFERENCES.values())


def effective_preferences(tenant) -> dict[str, bool]:
    """Every preference's state for ``tenant``, read in its own schema. The
    platform is not a store, so every preference is off there."""
    if tenant.schema_name == get_public_schema_name():
        return dict.fromkeys((*STORE_PREFERENCES, CHECKOUT_REMINDERS), False)

    with schema_context(tenant.schema_name):
        values = store_settings.store_settings(STORE_PREFERENCES.values())
        reminders = reminder_switch.reminders_are_sent()
    if not tenant.blog_enabled:
        values["NEWS_SITEMAP_ENABLED"] = False
    return {
        **{name: bool(values[key]) for name, key in STORE_PREFERENCES.items()},
        CHECKOUT_REMINDERS: reminders,
    }


def effective_features(tenant) -> dict[str, bool]:
    """Every feature's state for ``tenant``: its plan flag read off the row,
    its settings read in its own schema. The platform is not a store, so
    every feature is off there."""
    if tenant.schema_name == get_public_schema_name():
        return dict.fromkeys(STORE_FEATURES, False)

    # Several features share a gate (customer accounts gates eight), so the
    # distinct settings are read in one ``get_many``, not one read per gate.
    gates = {
        gate for feature in STORE_FEATURES.values() for gate in feature.settings
    }
    with schema_context(tenant.schema_name):
        values = store_settings.store_settings(
            {gate.setting_key for gate in gates}
        )
    setting_on = {gate: bool(values[gate.setting_key]) for gate in gates}
    return {
        name: (
            feature.plan is None
            or bool(getattr(tenant, feature.plan.feature_flag))
        )
        and all(setting_on[gate] for gate in feature.settings)
        for name, feature in STORE_FEATURES.items()
    }


def agent_commerce_on(tenant) -> bool:
    """Whether *tenant*'s agent commerce is on at both tiers: its plan flag
    and the merchant's switch, read in the active schema.

    The one value the agent gateway serves its surfaces on (MCP, UCP, ACP
    and the shopping chat at ``/chat``), folded into
    ``TenantConfig.agent_commerce_enabled``. The chat widget's own switch
    (``CHAT_WIDGET_ENABLED``) only hides the widget.
    """
    return bool(getattr(tenant, IsAgentCommerceEnabled.feature_flag)) and bool(
        store_settings.store_setting(IsAgentCommerceRuntimeEnabled.setting_key)
    )


def feature_on(name: str) -> bool:
    """Whether ``name`` is on for the store serving this request.

    The same decision the feature's permission classes make, so a
    serializer that withholds a feature's data answers exactly as the
    feature's endpoints do: the plan flag of the current tenant (the
    platform host has none and is never gated) and every setting it
    needs, read in the active schema.
    """
    feature = STORE_FEATURES[name]
    return (
        feature.plan is None
        or membership.tenant_plan_allows(feature.plan.feature_flag)
    ) and all(
        bool(store_settings.store_setting(gate.setting_key))
        for gate in feature.settings
    )


def withdrawal_takes_gift_cards() -> bool:
    """Whether the store's withdrawal form asks for an order or a gift card
    purchase: it sells gift cards, or somebody paid for one before it stopped.
    The right to withdraw from that purchase does not end with the switch.

    The platform host sells nothing, and its schema has no purchases table."""
    if db.connection.schema_name == get_public_schema_name():
        return False
    return (
        feature_on("gift_cards")
        or GiftCardPurchase.objects.filter(
            status=GiftCardPurchaseStatus.PAID
        ).exists()
    )
