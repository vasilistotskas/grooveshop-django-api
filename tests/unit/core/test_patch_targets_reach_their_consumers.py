"""A patch at a name's source must reach the modules that use the name.

`mock.patch("emails.send.send_email")` replaces `send_email` in the module
`emails.send`. A module that did `from emails.send import send_email` at its
top copied the name when it was imported, so the patch never reaches it:
the test calls the real function (or, under PEP 810, a `lazy from` that
first resolves inside the patch keeps the mock after the patch ends; see
`tests/utils/mock_leaks.py` and docs/testing.md, "Patching").

This test finds those patches without importing anything (no Django, no
test database), the way `test_no_impossible_import_guards.py` reads the
source: it collects every string target of `patch`, `mock.patch`,
`mocker.patch` and `monkeypatch.setattr` in `tests/` and `tests_mt/` as
`<module>.<Name>`, and every module-level `from <module> import <Name>`
(eager or `lazy`) in `src/`, and flags a target some `src/` module binds
that way. The module may be a third party's (`django.core.cache.cache`):
the copy a `from` import makes defeats a patch of Django's name as much as
a patch of ours.

`_BASELINE` is what exists today: for each `(test file, target)`, the
consumers (the modules of `src/` that bind the name at module level) the
patch was granted for. Each consumer is one baseline entry, `(test file,
target, consumer)`. It only shrinks, as import-linter's `ignore_imports`
does: fix the patch (patch the consumer, or import the module in the
consumer and call `module.name(...)`, docs/testing.md) and delete its
consumer. A patch that gains a consumer the baseline does not name fails,
even when the patch is already listed, because it misses that consumer
too. A second test fails for an entry that no longer occurs (a fixed
patch, or a consumer that no longer binds the name).

What this does not see: a second patch of a listed target in a file that
is already listed (the baseline is per file, target and consumer, not per
call), `patch.object(module, "name")` (the object is resolved by the test,
not by a string), a target built at run time, and a consumer that binds the
name from a re-exporting package other than the one the test patches.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.utils.mock_leaks import first_party_packages

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC = REPO_ROOT / "src"
TEST_ROOTS = ("tests", "tests_mt")

# BEGIN BASELINE
_BASELINE: dict[tuple[str, str], tuple[str, ...]] = {
    (
        "tests/integration/builder/test_persist_block_upgrades.py",
        "core.store_settings.store_setting",
    ): (
        "admin.dashboard.store.widgets",
        "b2b.services",
        "cart.managers.cart",
        "cart.managers.item",
        "cart.tasks",
        "contact.attachments",
        "contact.tasks",
        "contact.utils",
        "core.tasks",
        "emails.gates",
        "emails.tasks",
        "giftcard.services",
        "giftcard.tasks",
        "indexnow.service",
        "loyalty.services",
        "meta_capi.services",
        "order.accounting.movement",
        "order.accounting.mydata.config",
        "order.accounting.mydata.service",
        "order.checkout.service",
        "order.communications.review_request",
        "order.emails",
        "order.inventory.stock",
        "order.payments.payment_hold",
        "order.tasks.periodic",
        "product.views.review",
        "promotion.engine.evaluation",
        "recommendation.context",
        "search.params",
        "shipping.delivery",
        "user.models.account",
        "user.tasks",
    ),
    (
        "tests/integration/builder/test_persist_block_upgrades.py",
        "django_tenants.utils.tenant_context",
    ): (
        "agent.staff_connect",
        "core.management.commands.media_reference_audit",
        "devtools.demo_store",
        "order.webhooks.viva",
        "shipping_boxnow.views.webhook",
    ),
    (
        "tests/integration/cart/test_agent_token.py",
        "shipping_boxnow.client.BoxNowClient",
    ): (
        "shipping_boxnow.services",
    ),
    (
        "tests/integration/emails/test_golden_render_domains.py",
        "django.utils.timezone.now",
    ): (
        "cart.models.cart",
    ),
    (
        "tests/integration/emails/test_golden_render_ops.py",
        "django.utils.timezone.now",
    ): (
        "cart.models.cart",
    ),
    (
        "tests/integration/emails/test_golden_render_platform.py",
        "django.urls.reverse",
    ): (
        "admin.admin",
        "admin.dashboard.base",
        "admin.dashboard.store.widgets",
        "admin.displays",
        "admin.mixins",
        "admin.navigation",
        "admin.password_reset",
        "admin.platform_billing",
        "admin.profit",
        "admin.search",
        "admin.turnover",
        "agent.staff_connect",
        "b2b.admin",
        "builder.assistant",
        "builder.features",
        "contact.admin",
        "emails.admin",
        "giftcard.admin",
        "order.admin.document_urls",
        "order.admin.expense",
        "order.admin.order",
        "order.admin.retail_credit",
        "order.serializers.invoice",
        "product.admin.product",
        "product.admin.review",
        "product.admin.stock_history",
        "product.emails",
        "promotion.admin",
        "recommendation.admin",
        "shipping_acs.admin",
        "shipping_boxnow.admin",
        "tenant.admin",
        "tenant.deletion",
        "texts.admin",
        "user.admin",
    ),
    (
        "tests/integration/giftcard/test_giftcard_views.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/giftcard/test_giftcard_views.py",
        "tenant.membership.get_current_tenant",
    ): (
        "admin.admin",
        "admin.branding",
        "admin.navigation",
        "admin.password_reset",
        "agent.oidc",
        "agent.staff",
        "agent.staff_auth",
        "agent.staff_views",
        "builder.admin_views",
        "builder.staff_session",
        "recommendation.context",
        "tenant.customer_accounts",
        "tenant.views",
    ),
    (
        "tests/integration/notification/test_notification_task_copies.py",
        "tenant.features.feature_on",
    ): (
        "agent.staff_connect",
        "b2b.services",
        "builder.brain",
        "builder.services",
        "emails.gates",
        "loyalty.services",
        "order.emails",
        "order.serializers.order",
        "product.serializers.product",
        "search.serializers",
        "search.views.product",
        "tenant.customer_accounts",
    ),
    (
        "tests/integration/order/conftest.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_charge_recording.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_checkout_quote.py",
        "shipping_acs.client.AcsClient",
    ): (
        "shipping_acs.services",
    ),
    (
        "tests/integration/order/test_create_via_serializer.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_external_service_errors.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_foreign_currency_payment.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_foreign_currency_payment.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_foreign_currency_payment.py",
        "order.payments.payment.get_payment_provider_class",
    ): (
        "order.tasks.periodic",
        "pay_way.services",
    ),
    (
        "tests/integration/order/test_foreign_currency_payment.py",
        "order.payments.payment.registered_provider_codes",
    ): (
        "giftcard.serializers",
        "order.refunds.service",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_one_checkout_total.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_one_payable_link.py",
        "django.utils.timezone.now",
    ): (
        "cart.models.cart",
    ),
    (
        "tests/integration/order/test_one_payable_link.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_online_payment_hold.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_online_payment_hold.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_order_attribution.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_order_confirmation.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_order_legal_acceptance.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_order_meta_client_ip.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_overcharge.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_payment_after_cancel.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_payment_landed_without_webhook.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_payment_landed_without_webhook.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_payment_status_poll.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_payment_status_poll.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_pickup_order_address.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/integration/order/test_refund_attempts.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_refund_cancel_and_status.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_refund_order_errors.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_refund_webhook_and_cancel_cascade.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_service_order.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_service_payment_flow.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_settle_paid_providers.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_settled_payment_status_guard.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_specimen_receipt.py",
        "order.accounting.mydata.service.submit_document",
    ): (
        "order.accounting.mydata",
    ),
    (
        "tests/integration/order/test_stripe_amount_vs_order.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_stripe_order_first.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_stripe_order_first.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_stripe_refund_made.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_view_order_order.py",
        "order.payments.payment.get_payment_provider",
    ): (
        "order.payments.start",
        "order.refunds.refund_reconciliation",
        "order.views.order",
    ),
    (
        "tests/integration/order/test_view_order_order.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/order/test_viva_dispute_lifecycle.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_viva_payment_requires_amount_and_currency.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/order/test_viva_webhook_verification.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/integration/product/pricing/test_api.py",
        "django.utils.timezone.now",
    ): (
        "cart.models.cart",
    ),
    (
        "tests/integration/product/pricing/test_price_records.py",
        "django.utils.timezone.now",
    ): (
        "cart.models.cart",
    ),
    (
        "tests/integration/promotion/test_public_offers.py",
        "tenant.membership.get_current_tenant",
    ): (
        "admin.admin",
        "admin.branding",
        "admin.navigation",
        "admin.password_reset",
        "agent.oidc",
        "agent.staff",
        "agent.staff_auth",
        "agent.staff_views",
        "builder.admin_views",
        "builder.staff_session",
        "recommendation.context",
        "tenant.customer_accounts",
        "tenant.views",
    ),
    (
        "tests/integration/shipping/test_carrier_unavailable.py",
        "shipping_acs.client.AcsClient",
    ): (
        "shipping_acs.services",
    ),
    (
        "tests/integration/shipping/test_carrier_unavailable.py",
        "shipping_boxnow.client.BoxNowClient",
    ): (
        "shipping_boxnow.services",
    ),
    (
        "tests/integration/shipping/test_pickup_point_lists_purge.py",
        "core.cache.invalidation.mark_surface_stale",
    ): (
        "builder.media_services",
        "core.management.commands.backfill_image_dimensions",
        "product.pricing.service",
        "promotion.admin",
        "promotion.offer_sync",
    ),
    (
        "tests/integration/shipping/test_product_shipping_view.py",
        "shipping_acs.client.AcsClient",
    ): (
        "shipping_acs.services",
    ),
    (
        "tests/integration/shipping_acs/test_address_validation.py",
        "shipping_acs.client.AcsClient",
    ): (
        "shipping_acs.services",
    ),
    (
        "tests/integration/shipping_boxnow/test_api.py",
        "shipping_boxnow.client.BoxNowClient",
    ): (
        "shipping_boxnow.services",
    ),
    (
        "tests/integration/shipping_boxnow/test_order_create_with_boxnow.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/shipping_boxnow/test_webhook_endpoint.py",
        "django_tenants.utils.schema_context",
    ): (
        "admin.forms",
        "admin.log_actors",
        "admin.password_reset",
        "admin.signals",
        "admin.staff_mfa",
        "agent.staff_auth",
        "builder.session_api",
        "builder.staff_session",
        "core.management.commands.check_store_settings",
        "core.management.commands.clear_cache",
        "core.management.commands.reset_staff_mfa",
        "devtools.anonymise.engine",
        "devtools.demo_store",
        "devtools.management.commands.seed_all",
        "devtools.management.commands.seed_demo_store",
        "devtools.tasks",
        "emails.events",
        "emails.render",
        "indexnow.service",
        "meili.batching",
        "order.signals.handlers",
        "order.webhooks.stripe_tenant",
        "order.webhooks.viva",
        "page_config.management.commands.legal_text_status",
        "promotion.offer_sync",
        "recommendation.management.commands.backfill_recommendation_slots",
        "scheduler.models",
        "shipping.services",
        "shipping_boxnow.views.webhook",
        "tenant.api_tokens",
        "tenant.auth_backends",
        "tenant.features",
        "tenant.management.commands.backfill_extra_settings_defaults",
        "tenant.management.commands.validate_platform_email",
        "tenant.reference_guard",
        "tenant.staff_actors",
    ),
    (
        "tests/integration/shipping_boxnow/test_webhook_endpoint.py",
        "django_tenants.utils.tenant_context",
    ): (
        "agent.staff_connect",
        "core.management.commands.media_reference_audit",
        "devtools.demo_store",
        "order.webhooks.viva",
        "shipping_boxnow.views.webhook",
    ),
    (
        "tests/integration/tenant/test_legal_identity.py",
        "tenant.legal_identity.merchant_legal_identity",
    ): (
        "admin.dashboard.store.widgets",
        "tenant.views",
    ),
    (
        "tests/integration/tenant/test_offboarding.py",
        "django_tenants.utils.schema_context",
    ): (
        "admin.forms",
        "admin.log_actors",
        "admin.password_reset",
        "admin.signals",
        "admin.staff_mfa",
        "agent.staff_auth",
        "builder.session_api",
        "builder.staff_session",
        "core.management.commands.check_store_settings",
        "core.management.commands.clear_cache",
        "core.management.commands.reset_staff_mfa",
        "devtools.anonymise.engine",
        "devtools.demo_store",
        "devtools.management.commands.seed_all",
        "devtools.management.commands.seed_demo_store",
        "devtools.tasks",
        "emails.events",
        "emails.render",
        "indexnow.service",
        "meili.batching",
        "order.signals.handlers",
        "order.webhooks.stripe_tenant",
        "order.webhooks.viva",
        "page_config.management.commands.legal_text_status",
        "promotion.offer_sync",
        "recommendation.management.commands.backfill_recommendation_slots",
        "scheduler.models",
        "shipping.services",
        "shipping_boxnow.views.webhook",
        "tenant.api_tokens",
        "tenant.auth_backends",
        "tenant.features",
        "tenant.management.commands.backfill_extra_settings_defaults",
        "tenant.management.commands.validate_platform_email",
        "tenant.reference_guard",
        "tenant.staff_actors",
    ),
    (
        "tests/integration/tenant/test_plan_flag_enforcement.py",
        "tenant.membership.get_current_tenant",
    ): (
        "admin.admin",
        "admin.branding",
        "admin.navigation",
        "admin.password_reset",
        "agent.oidc",
        "agent.staff",
        "agent.staff_auth",
        "agent.staff_views",
        "builder.admin_views",
        "builder.staff_session",
        "recommendation.context",
        "tenant.customer_accounts",
        "tenant.views",
    ),
    (
        "tests/integration/tenant/test_provisioning_gaps.py",
        "django_tenants.utils.tenant_context",
    ): (
        "agent.staff_connect",
        "core.management.commands.media_reference_audit",
        "devtools.demo_store",
        "order.webhooks.viva",
        "shipping_boxnow.views.webhook",
    ),
    (
        "tests/integration/tenant/test_provisioning_gaps.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/integration/tenant/test_tenant_lifecycle.py",
        "tenant.celery.dispatch_on_commit",
    ): (
        "admin.password_reset",
        "agent.outbox",
        "b2b.services",
        "blog.signals",
        "contact.serializers",
        "contact.signals",
        "core.cache.edge",
        "core.cache.invalidation",
        "giftcard.admin",
        "giftcard.services",
        "giftcard.signals",
        "loyalty.signals",
        "meili.apps",
        "meili.batching",
        "meta_capi.signals",
        "meta_capi.tasks",
        "notification.signals",
        "order.accounting.credit_documents",
        "order.payments.disputes",
        "order.signals.handlers",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "order.webhooks.viva",
        "page_config.signals",
        "product.serializers.review",
        "product.signals",
        "product.tasks",
        "product.views.alert",
        "promotion.offer_sync",
        "recommendation.order_email",
        "recommendation.signals",
        "shipping_acs.admin",
        "shipping_acs.services",
        "tenant.switches",
        "user.adapter",
        "user.services.subscription",
        "user.signals",
        "user.views.account",
        "user.views.subscription",
    ),
    (
        "tests/unit/b2b/test_services.py",
        "tenant.membership.tenant_plan_allows",
    ): (
        "admin.features",
        "giftcard.services",
        "promotion.engine.evaluation",
        "recommendation.context",
    ),
    (
        "tests/unit/core/cache/test_nuxt_purge.py",
        "tenant.membership.bound_tenant",
    ): (
        "admin.dashboard.store.widgets",
        "admin.displays",
        "agent.outbox",
        "builder.assistant",
        "builder.brand_guide",
        "builder.page_text",
        "builder.published",
        "builder.services",
        "builder.views.brain",
        "core.adapter",
        "core.cache.edge",
        "core.utils.email_context",
        "core.utils.tenant_urls",
        "emails.recipients",
        "emails.send",
        "emails.sender",
        "indexnow.service",
        "meta_capi.services",
        "order.checkout.attribution_service",
        "page_config.legal_guard",
        "shipping.models.rate",
        "tenant.admin",
        "tenant.credentials",
        "texts.views",
        "user.adapter",
    ),
    (
        "tests/unit/devtools/test_demo_account.py",
        "core.cache.invalidation.mark_surface_stale",
    ): (
        "builder.media_services",
        "core.management.commands.backfill_image_dimensions",
        "product.pricing.service",
        "promotion.admin",
        "promotion.offer_sync",
    ),
    (
        "tests/unit/devtools/utils/test_profiler.py",
        "django.db.connection",
    ): (
        "admin.password_reset",
        "agent.outbox",
        "agent.staff",
        "blog.icons",
        "builder.brain",
        "builder.management.commands.builder_rewrite_backups",
        "builder.management.commands.persist_block_upgrades",
        "builder.media_services",
        "builder.page_text",
        "builder.published",
        "builder.services",
        "core.api.health_api",
        "core.cache.edge",
        "core.db.locks",
        "core.logging",
        "core.management.commands.migration_preflight",
        "core.middleware.allauth_ratelimit",
        "core.models",
        "core.rosetta_access",
        "core.sweeps",
        "core.utils.rich_text_images",
        "country.filters",
        "devtools.anonymise.engine",
        "devtools.anonymise.scan",
        "devtools.demo_store",
        "devtools.management.commands.seed_all",
        "devtools.utils.profiler",
        "emails.admin",
        "emails.events",
        "emails.optout",
        "emails.render",
        "emails.sender",
        "emails.transport",
        "giftcard.services",
        "giftcard.tasks",
        "indexnow.service",
        "loyalty.signals",
        "meili._client",
        "meili.batching",
        "meili.management.commands.meilisearch_apply_settings",
        "meili.management.commands.meilisearch_drop",
        "meili.management.commands.meilisearch_sync_all_indexes",
        "meili.models",
        "meta_capi.tasks",
        "notification.groups",
        "notification.migrations.0017_notification_link_storefront_path",
        "order.management.commands.backfill_line_snapshots",
        "order.payments.payment_binding",
        "order.signals.handlers",
        "order.tasks.periodic",
        "order.webhooks.stripe_tenant",
        "order.webhooks.viva",
        "page_config.content_pages",
        "product.alerts",
        "product.serializers.product",
        "product.tasks",
        "promotion.offer_sync",
        "region.filters",
        "shipping.admin",
        "shipping.services",
        "shipping_acs.management.commands.reconcile_acs_cod",
        "shipping_acs.management.commands.reconcile_acs_order_status",
        "shipping_acs.tasks",
        "shipping_boxnow.locks",
        "shipping_boxnow.tasks",
        "tenant.admin",
        "tenant.ai_usage",
        "tenant.cache",
        "tenant.celery",
        "tenant.credentials",
        "tenant.management.commands.drop_public_tenant_residue",
        "tenant.management.commands.rotate_tenant_secrets",
        "tenant.membership",
        "tenant.middleware",
        "tenant.settings_metadata",
        "tenant.signals",
        "tenant.storage",
        "tenant.switches",
        "tenant.views",
        "texts.admin",
        "texts.services",
        "user.services.gdpr",
    ),
    (
        "tests/unit/giftcard/test_purchase_lifecycle.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/unit/giftcard/test_purchase_payment_reversals.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/unit/meili/test_apply_settings_command.py",
        "django_tenants.utils.tenant_context",
    ): (
        "agent.staff_connect",
        "core.management.commands.media_reference_audit",
        "devtools.demo_store",
        "order.webhooks.viva",
        "shipping_boxnow.views.webhook",
    ),
    (
        "tests/unit/meili/test_batching.py",
        "meili._client.client",
    ): (
        "builder.brain",
        "meili.management.commands.meilisearch_drop",
        "meili.management.commands.meilisearch_enable_experimental",
        "meili.management.commands.meilisearch_inspect_index",
        "meili.management.commands.meilisearch_sync_all_indexes",
        "meili.management.commands.meilisearch_sync_index",
        "meili.management.commands.meilisearch_update_index_settings",
        "meili.management.commands.meilisearch_update_ranking",
        "meili.models",
        "meili.querysets",
        "search.tasks",
    ),
    (
        "tests/unit/meili/test_index_provisioning.py",
        "meili._client.client",
    ): (
        "builder.brain",
        "meili.management.commands.meilisearch_drop",
        "meili.management.commands.meilisearch_enable_experimental",
        "meili.management.commands.meilisearch_inspect_index",
        "meili.management.commands.meilisearch_sync_all_indexes",
        "meili.management.commands.meilisearch_sync_index",
        "meili.management.commands.meilisearch_update_index_settings",
        "meili.management.commands.meilisearch_update_ranking",
        "meili.models",
        "meili.querysets",
        "search.tasks",
    ),
    (
        "tests/unit/meili/test_task_branches.py",
        "meili._client.client",
    ): (
        "builder.brain",
        "meili.management.commands.meilisearch_drop",
        "meili.management.commands.meilisearch_enable_experimental",
        "meili.management.commands.meilisearch_inspect_index",
        "meili.management.commands.meilisearch_sync_all_indexes",
        "meili.management.commands.meilisearch_sync_index",
        "meili.management.commands.meilisearch_update_index_settings",
        "meili.management.commands.meilisearch_update_ranking",
        "meili.models",
        "meili.querysets",
        "search.tasks",
    ),
    (
        "tests/unit/meili/test_tasks.py",
        "meili._client.client",
    ): (
        "builder.brain",
        "meili.management.commands.meilisearch_drop",
        "meili.management.commands.meilisearch_enable_experimental",
        "meili.management.commands.meilisearch_inspect_index",
        "meili.management.commands.meilisearch_sync_all_indexes",
        "meili.management.commands.meilisearch_sync_index",
        "meili.management.commands.meilisearch_update_index_settings",
        "meili.management.commands.meilisearch_update_ranking",
        "meili.models",
        "meili.querysets",
        "search.tasks",
    ),
    (
        "tests/unit/order/test_agent_payment.py",
        "emails.send.send_email",
    ): (
        "b2b.tasks",
        "builder.scheduling",
        "contact.tasks",
        "giftcard.tasks",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.tasks.periodic",
        "order.webhooks.stripe",
        "product.tasks",
        "shipping.alerts",
        "shipping_acs.services",
        "shipping_acs.tasks",
        "tenant.billing",
        "tenant.tasks",
        "user.services.subscription_mail",
        "user.tasks",
    ),
    (
        "tests/unit/order/test_agent_payment.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/unit/order/test_payment.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/unit/order/test_payment_amount.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/unit/order/test_payment_events.py",
        "redis.Redis",
    ): (
        "core.api.health_api",
    ),
    (
        "tests/unit/order/test_payment_tenant_metadata.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/unit/search/test_blog_gate.py",
        "tenant.membership.get_current_tenant",
    ): (
        "admin.admin",
        "admin.branding",
        "admin.navigation",
        "admin.password_reset",
        "agent.oidc",
        "agent.staff",
        "agent.staff_auth",
        "agent.staff_views",
        "builder.admin_views",
        "builder.staff_session",
        "recommendation.context",
        "tenant.customer_accounts",
        "tenant.views",
    ),
    (
        "tests/unit/shipping/test_zone_cache_invalidation.py",
        "core.cache.invalidation.mark_surface_stale",
    ): (
        "builder.media_services",
        "core.management.commands.backfill_image_dimensions",
        "product.pricing.service",
        "promotion.admin",
        "promotion.offer_sync",
    ),
    (
        "tests/unit/shipping_acs/test_dynamic_pricing.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/unit/shipping_acs/test_dynamic_pricing.py",
        "shipping_acs.client.AcsClient",
    ): (
        "shipping_acs.services",
    ),
    (
        "tests/unit/shipping_boxnow/test_client.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/unit/shipping_boxnow/test_client_error_mapping.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/unit/shipping_boxnow/test_locker_catalogue.py",
        "core.cache.invalidation.mark_surface_stale",
    ): (
        "builder.media_services",
        "core.management.commands.backfill_image_dimensions",
        "product.pricing.service",
        "promotion.admin",
        "promotion.offer_sync",
    ),
    (
        "tests/unit/shipping_boxnow/test_locker_catalogue.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/unit/shipping_boxnow/test_orphan_parcel.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/unit/shipping_boxnow/test_poll_tracking_batch.py",
        "django.core.cache.cache",
    ): (
        "admin.dashboard.cache",
        "admin.password_reset",
        "admin.staff_mfa",
        "builder.data_purge",
        "builder.presence",
        "builder.published",
        "cart.agent_token",
        "core.cache.edge",
        "core.cache.service",
        "core.management.commands.clear_cache",
        "core.management.commands.import_po_to_translations",
        "core.management.commands.translation_overlay_audit",
        "core.middleware.allauth_ratelimit",
        "core.middleware.translation_reload",
        "core.signals.rosetta",
        "core.tasks",
        "core.tickets",
        "emails.send",
        "emails.testsend",
        "loyalty.signals",
        "notification.signals",
        "order.tasks.email",
        "order.tasks.fiscal",
        "order.webhooks.viva",
        "promotion.migrations.0007_drop_cache_window_cursor",
        "promotion.offer_sync",
        "recommendation.context",
        "shipping_acs.concurrency",
        "shipping_acs.services",
        "shipping_acs.views.address_validation",
        "tenant.middleware",
        "tenant.staff_login_limits",
        "tenant.tasks",
        "tenant.views",
        "texts.views",
    ),
    (
        "tests/unit/shipping_boxnow/test_webhook_signature.py",
        "hmac.compare_digest",
    ): (
        "tenant.api_tokens",
    ),
    (
        "tests/unit/tenant/test_allauth_adapter.py",
        "django_tenants.utils.schema_context",
    ): (
        "admin.forms",
        "admin.log_actors",
        "admin.password_reset",
        "admin.signals",
        "admin.staff_mfa",
        "agent.staff_auth",
        "builder.session_api",
        "builder.staff_session",
        "core.management.commands.check_store_settings",
        "core.management.commands.clear_cache",
        "core.management.commands.reset_staff_mfa",
        "devtools.anonymise.engine",
        "devtools.demo_store",
        "devtools.management.commands.seed_all",
        "devtools.management.commands.seed_demo_store",
        "devtools.tasks",
        "emails.events",
        "emails.render",
        "indexnow.service",
        "meili.batching",
        "order.signals.handlers",
        "order.webhooks.stripe_tenant",
        "order.webhooks.viva",
        "page_config.management.commands.legal_text_status",
        "promotion.offer_sync",
        "recommendation.management.commands.backfill_recommendation_slots",
        "scheduler.models",
        "shipping.services",
        "shipping_boxnow.views.webhook",
        "tenant.api_tokens",
        "tenant.auth_backends",
        "tenant.features",
        "tenant.management.commands.backfill_extra_settings_defaults",
        "tenant.management.commands.validate_platform_email",
        "tenant.reference_guard",
        "tenant.staff_actors",
    ),
    (
        "tests/unit/tenant/test_locale_legal_guard.py",
        "django_tenants.utils.schema_exists",
    ): (
        "tenant.reference_guard",
    ),
    (
        "tests/unit/tenant/test_locale_legal_guard.py",
        "django_tenants.utils.tenant_context",
    ): (
        "agent.staff_connect",
        "core.management.commands.media_reference_audit",
        "devtools.demo_store",
        "order.webhooks.viva",
        "shipping_boxnow.views.webhook",
    ),
    (
        "tests/unit/tenant/test_switch_purges_store_pages.py",
        "core.cache.nuxt.is_configured",
    ): (
        "admin.admin",
    ),
    (
        "tests/unit/tenant/test_usersessions_middleware.py",
        "django_tenants.utils.schema_context",
    ): (
        "admin.forms",
        "admin.log_actors",
        "admin.password_reset",
        "admin.signals",
        "admin.staff_mfa",
        "agent.staff_auth",
        "builder.session_api",
        "builder.staff_session",
        "core.management.commands.check_store_settings",
        "core.management.commands.clear_cache",
        "core.management.commands.reset_staff_mfa",
        "devtools.anonymise.engine",
        "devtools.demo_store",
        "devtools.management.commands.seed_all",
        "devtools.management.commands.seed_demo_store",
        "devtools.tasks",
        "emails.events",
        "emails.render",
        "indexnow.service",
        "meili.batching",
        "order.signals.handlers",
        "order.webhooks.stripe_tenant",
        "order.webhooks.viva",
        "page_config.management.commands.legal_text_status",
        "promotion.offer_sync",
        "recommendation.management.commands.backfill_recommendation_slots",
        "scheduler.models",
        "shipping.services",
        "shipping_boxnow.views.webhook",
        "tenant.api_tokens",
        "tenant.auth_backends",
        "tenant.features",
        "tenant.management.commands.backfill_extra_settings_defaults",
        "tenant.management.commands.validate_platform_email",
        "tenant.reference_guard",
        "tenant.staff_actors",
    ),
    (
        "tests/utils/fake_stripe.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
    (
        "tests/utils/stripe_refunds.py",
        "tenant.credentials.stripe_credentials",
    ): (
        "order.payments.payment_fees",
    ),
}
_BASELINE_ENTRIES: frozenset[tuple[str, str, str]] = frozenset(
    (file, target, consumer)
    for (file, target), consumers in _BASELINE.items()
    for consumer in consumers
)
# END BASELINE


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _source_modules() -> dict[str, Path]:
    """Every module of the first-party packages, by dotted name."""
    packages = first_party_packages()
    return {
        _module_name(path): path
        for path in SRC.rglob("*.py")
        if path.relative_to(SRC).parts[0] in packages
    }


def _is_type_checking(test: ast.expr) -> bool:
    match test:
        case ast.Name(id="TYPE_CHECKING") | ast.Attribute(attr="TYPE_CHECKING"):
            return True
    return False


def _module_level_from_imports(tree: ast.Module) -> Iterator[ast.ImportFrom]:
    """Every `from x import y` that runs when the module is imported.

    That is the ones in `if`, `try`, `with` and loops at the top of the
    module, not those in a function or class body, and not those under
    `if TYPE_CHECKING:`, which never run.
    """
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ):
            continue
        if isinstance(node, ast.ImportFrom):
            yield node
            continue
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            stack.extend(node.orelse)
            continue
        stack.extend(
            child
            for child in ast.iter_child_nodes(node)
            if isinstance(child, ast.stmt | ast.excepthandler | ast.match_case)
        )


def _bound_names(
    source: str, module: str, *, is_package: bool
) -> set[tuple[str, str]]:
    """`(source module, name)` of each module-level from-import of `source`
    (a module called `module`)."""
    package = module if is_package else module.rpartition(".")[0]
    bound = set()
    for node in _module_level_from_imports(ast.parse(source)):
        if node.level:
            base = package.split(".")
            base = base[: len(base) - (node.level - 1)]
            origin = ".".join([*base, *([node.module] if node.module else [])])
        else:
            origin = node.module or ""
        bound.update((origin, alias.name) for alias in node.names)
    return bound


def _patch_aliases(tree: ast.Module) -> set[str]:
    """Names `patch` is imported under (`from unittest.mock import patch as p`)."""
    return {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "unittest.mock"
        for alias in node.names
        if alias.name == "patch" and alias.asname
    }


def _is_patch_call(func: ast.expr, aliases: set[str]) -> bool:
    match func:
        case ast.Name(id=name):
            return name == "patch" or name in aliases
        case ast.Attribute(attr="patch", value=ast.Name(id="mock" | "mocker")):
            return True
        case ast.Attribute(
            attr="patch",
            value=ast.Attribute(attr="mock", value=ast.Name(id="unittest")),
        ):
            return True
        case ast.Attribute(attr="setattr", value=ast.Name(id="monkeypatch")):
            return True
    return False


def _patch_targets(source: str) -> list[str]:
    """Every literal string target a patch call of `source` names."""
    tree = ast.parse(source)
    aliases = _patch_aliases(tree)
    return [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _is_patch_call(node.func, aliases)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ]


def _consumers() -> dict[tuple[str, str], frozenset[str]]:
    """`(module, name)` -> the modules of `src/` that bind the name with a
    module-level `from <module> import <name>`."""
    consumers: dict[tuple[str, str], set[str]] = {}
    for module, path in _source_modules().items():
        for binding in _bound_names(
            path.read_text(encoding="utf-8"),
            module,
            is_package=path.name == "__init__.py",
        ):
            consumers.setdefault(binding, set()).add(module)
    return {binding: frozenset(found) for binding, found in consumers.items()}


def _patch_calls() -> list[tuple[str, str, str]]:
    """`(test file, module, name)` of every patch call with a dotted string
    target, in `tests/` and `tests_mt/`."""
    calls = []
    for root in TEST_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            relative = path.relative_to(REPO_ROOT).as_posix()
            for target in _patch_targets(path.read_text(encoding="utf-8")):
                module, _, name = target.rpartition(".")
                if module:
                    calls.append((relative, module, name))
    return calls


def defeated_patches(
    calls: list[tuple[str, str, str]],
    consumers: dict[tuple[str, str], frozenset[str]],
) -> set[tuple[str, str, str]]:
    """`(test file, target, consumer module)` of each patch whose name a
    module of `src/` binds at module level, once per consumer."""
    return {
        (file, f"{module}.{name}", consumer)
        for file, module, name in calls
        if (module, name) in consumers
        for consumer in consumers[module, name]
    }


def compare_to_baseline(
    defeated: set[tuple[str, str, str]],
    baseline: frozenset[tuple[str, str, str]],
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """`(new, gone)`: the defeated patches no baseline entry names, and the
    baseline entries no defeated patch matches any more."""
    return sorted(defeated - baseline), sorted(baseline - defeated)


def _lines(entries: list[tuple[str, str, str]]) -> str:
    return "\n  ".join(
        f"{file}: {target} (consumer: {consumer})"
        for file, target, consumer in entries
    )


def test_no_new_patch_is_defeated_by_a_module_level_import():
    defeated = defeated_patches(_patch_calls(), _consumers())
    assert defeated, (
        "No patch was found at all: the detector is broken, not the tests."
    )

    new, _ = compare_to_baseline(defeated, _BASELINE_ENTRIES)

    assert not new, (
        "These patches name a name that a module of src/ (the consumer) "
        "imports at its top with `from <module> import <name>`, so the "
        "patch at the source never reaches that consumer (and under "
        "`lazy from` can leak into it). The baseline names the consumers "
        "each patch was granted for, so a patch that already has a "
        "baseline line fails for a consumer added later. Patch the name "
        "where it is looked up (the consumer), or import the module in the "
        "consumer and call `module.name(...)` (docs/testing.md, "
        "'Patching'), never add to the baseline:\n  " + _lines(new)
    )


def test_the_baseline_lists_only_patches_that_still_exist():
    _, gone = compare_to_baseline(
        defeated_patches(_patch_calls(), _consumers()), _BASELINE_ENTRIES
    )

    assert not gone, (
        "These baseline lines no longer occur: the patch was fixed or "
        "removed, or the consumer no longer binds the name. Delete them "
        "from _BASELINE so the list only shrinks:\n  " + _lines(gone)
    )


def test_a_new_consumer_of_a_baselined_target_is_new():
    calls = [("tests/a.py", "emails.send", "send_email")]
    baseline = frozenset({("tests/a.py", "emails.send.send_email", "order.x")})
    before = defeated_patches(
        calls, {("emails.send", "send_email"): frozenset({"order.x"})}
    )
    after = defeated_patches(
        calls,
        {("emails.send", "send_email"): frozenset({"order.x", "builder.y"})},
    )

    assert compare_to_baseline(before, baseline) == ([], [])
    assert compare_to_baseline(after, baseline) == (
        [("tests/a.py", "emails.send.send_email", "builder.y")],
        [],
    )


def test_a_consumer_that_stopped_binding_the_name_is_gone():
    calls = [("tests/a.py", "emails.send", "send_email")]
    baseline = frozenset(
        {
            ("tests/a.py", "emails.send.send_email", "order.x"),
            ("tests/a.py", "emails.send.send_email", "builder.y"),
        }
    )
    defeated = defeated_patches(
        calls, {("emails.send", "send_email"): frozenset({"order.x"})}
    )

    assert compare_to_baseline(defeated, baseline) == (
        [],
        [("tests/a.py", "emails.send.send_email", "builder.y")],
    )


def test_the_detector_reads_a_seeded_offender():
    bound = _bound_names(
        "from emails.send import send_email\n"
        "from . import signals\n"
        "from .models import Order as O\n"
        "from ..core import util\n"
        "try:\n"
        "    from a import b\n"
        "except ImportError:\n"
        "    from c import d\n"
        "if flag:\n"
        "    lazy from e import f\n",
        "order.service",
        is_package=False,
    )

    assert bound == {
        ("emails.send", "send_email"),
        ("order", "signals"),
        ("order.models", "Order"),
        ("core", "util"),
        ("a", "b"),
        ("c", "d"),
        ("e", "f"),
    }
    assert _patch_targets(
        'patch("x.y.Z")\n'
        'mock.patch("x.y.A", new=1)\n'
        '@mocker.patch("x.y.B")\n'
        "def t(): ...\n"
        'monkeypatch.setattr(\n    "x.y.C",\n    1,\n)\n'
        'unittest.mock.patch("x.y.D")\n'
    ) == ["x.y.Z", "x.y.A", "x.y.B", "x.y.C", "x.y.D"]


def test_the_detector_leaves_legitimate_code_alone():
    bound = _bound_names(
        "from typing import TYPE_CHECKING\n"
        "import emails.send\n"
        "if TYPE_CHECKING:\n"
        "    from emails.send import send_email\n"
        "def f():\n"
        "    from emails.send import send_email\n"
        "class K:\n"
        "    from emails.send import send_email\n",
        "order.service",
        is_package=False,
    )

    assert bound == {("typing", "TYPE_CHECKING")}
    assert (
        _patch_targets(
            'patch.object(mod, "x")\n'
            'client.patch("/api/v1/x")\n'
            'self.client.patch("/api/v1/y")\n'
            "patch(target)\n"
            'monkeypatch.setattr(obj, "name", 1)\n'
            'mock.patch.dict("x.y.Z", {})\n'
        )
        == []
    )


def test_a_package_resolves_relative_imports_from_itself():
    bound = _bound_names(
        "from . import signals\nfrom .models import X\n",
        "order.models",
        is_package=True,
    )

    assert bound == {
        ("order.models", "signals"),
        ("order.models.models", "X"),
    }
