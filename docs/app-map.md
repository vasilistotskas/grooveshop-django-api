# App map

Every Django app in this repository: what it owns, where its entry points
are, and the doc to read before changing it (an entry says so when
there is none). The code wins over this
page: when they differ, fix the page in the same change.
`tests/unit/test_doc_references.py` fails when an app under `src/` is not
named here, and when a path named here does not exist.

## Layout

- **Source lives in `src/`.** Every app, `src/settings/` and the `asgi`
  package are in `src/`, and `src/` is on the Python path, so an import
  names the app and never `src` (`from order.checkout.service import ...`). A file
  is named by its path (`src/order/checkout/service.py`), a module by its dotted
  name (`order.checkout.service`). Apps are flat: one folder per app, no nesting.
- **Two app lists.** `SHARED_APPS` migrate into the `public` schema,
  `TENANT_APPS` into every store's own schema, and `INSTALLED_APPS` is
  their union (`src/settings/application.py`). The list an app is in decides where its
  tables live, and so which host can serve it. The headings below follow
  the lists. The cross-service view is
  `grooveshop-docs/src/dev/platform/multi-tenancy.md`.
- **A module becomes a package at about 500 lines.** `services.py` turns
  into `services/` with one module per subject, and every import site
  moves in the same change (no re-export shim). No module is over
  1,000 lines unless its docstring says why it is one unit
  (`tests/unit/test_module_size.py`).
- **Tasks live in `tasks`, receivers in `signals`.** A Celery task is
  defined in the app's `tasks` module (or package), a signal receiver in
  its `signals` module (or package), and the receivers are connected by
  importing that module from the app's `AppConfig.ready()`. A task that
  changes module keeps its registered name (`name="<its old dotted path>"`).
- **An app's cache surfaces live in its `cache_surfaces` module**, as a
  `SURFACES` tuple of `CacheSurface`s that
  `core.cache.surfaces.register_default_surfaces` collects at boot.
- **Imports between apps are contracts.** `[tool.importlinter]` in
  `pyproject.toml` lists what may import what; run
  `PYTHONPATH=src uv run lint-imports` (it puts only the working directory
  on the path).

## Settings, URLs and ASGI

- **`src/settings/`** is one package, one module per concern, and
  `DJANGO_SETTINGS_MODULE` is `settings`: `src/settings/__init__.py`
  star-imports the modules in the order the settings are evaluated in.
  `SYSTEM_ENV` (`dev`, `ci`, `staging`, `production`) switches the
  environment-specific behaviour. Everything else comes from `.env`
  through python-dotenv.
- **`src/urls/__init__.py`** is `ROOT_URLCONF` and mounts every app under
  `api/v1/`. It is built from named groups so two hosts can serve
  different subsets: `_root_shared_patterns`, `_shared_i18n_patterns`,
  `_storefront_i18n_patterns` and `_storefront_admin_i18n_patterns`.
  `public_shared_urlpatterns` is what the platform host serves, and
  `src/tenant/urls_public.py` (`PUBLIC_SCHEMA_URLCONF`) adds the platform
  admin to it. A store's catalogue API does not exist on the platform host.
- **`src/asgi/__init__.py`** builds the Channels `ProtocolTypeRouter`:
  HTTP goes to Django, WebSocket goes through
  `AllowedHostsOriginValidator`, `TenantWebsocketMiddleware` and
  `TokenAuthMiddlewareStack` to `ws/notifications/` and
  `NotificationConsumer`. The service is ASGI only: Gunicorn with Uvicorn
  workers in production, `uvicorn asgi:application --reload` locally.
- **`src/asgi/warm_up.py`** warms each Gunicorn worker up before it accepts
  connections (`gunicorn.conf.py`, `post_worker_init`): it loads the URL
  configurations and reads a few public pages of the oldest active store to
  itself, only of features the store has on, for 30 seconds at most. Without
  it a worker loads them on its first request, which is a visitor's: the
  startup probe is one request and reaches one worker of the pod. The worker
  starts in every case. A warm-up that raises or runs out of time is a WARNING
  of the logger `asgi.warm_up`; a read answered with a 500 is an ERROR of
  `django.request`, as a visitor's is, and the last line counts the reads not
  answered 200. Its reads carry the correlation id `warm-up` in the access log.

## Shared apps (the `public` schema)

### `core/`

Shared infrastructure. Models: `Translation` (the database overlay of the
translation catalogue), `SweepCursor`, `UnreferencedFile` and `CachePurgeLog`
(`src/core/cache/models.py`). It owns:

- the abstract models (`src/core/models.py`) and the custom fields
  (`src/core/fields/`);
- `BaseModelViewSet` (`src/core/api/views.py`), the health and settings
  endpoints (`src/core/api/health_api.py`, `src/core/api/settings_api.py`),
  permissions (`src/core/api/permissions.py`), Knox token authentication
  (`src/core/api/tokens.py`), the throttle bases and the shared throttles
  (`src/core/api/throttling.py`; an app's own are in its `throttles.py`) and
  the per-action serializer and OpenAPI config (`src/core/api/action_config.py`)
  and the OpenAPI helpers (`src/core/api/schema.py`);
- filters, pagination and managers (`src/core/filters/`,
  `src/core/pagination/`, `src/core/managers/`);
- the Celery app (`src/core/celery.py`) and the transport its publishing
  connections use while RabbitMQ blocks publishers (`src/core/broker.py`,
  `docs/deferred-dispatch.md`), `MonitoredTask`
  (`src/core/monitored_task.py`), `OrderEventSenderTask` and
  `mark_order_event_log_failed` (`src/core/order_event_log.py`), the system
  tasks (`src/core/tasks.py`),
  the retry sets (`src/core/retry.py`), the retention helper
  (`src/core/retention.py`) and the sweep of uploaded files nothing uses
  (`src/core/unreferenced_files.py`);
- the session engine (`src/core/session_store.py`), the cache backend
  (`src/core/cache_backend.py`) and the cache surface registry
  (`src/core/cache/`), with the surfaces no single app owns (settings,
  storefront pages, sitemap and SEO);
- middleware (`src/core/middleware/`) and the email templates
  (`src/core/templates/`).

Read `docs/core-patterns.md`, `docs/client-ip.md`,
`docs/error-contract.md`, `docs/image-uploads.md`, `docs/rich-text.md`,
`docs/safe-fetch.md`, `docs/unreferenced-files.md`,
`docs/celery-results.md` and `docs/migrations.md` for the part you touch.

### `tenant/`

The multi-tenancy control plane. Models: `Tenant` (the django-tenants
`TenantMixin`, with branding, plan flags and every per-store credential
field), `TenantDomain`, `UserTenantMembership` (staff roles),
`PlatformStaffToken`, `TenantArchive`, `TenantStatsSnapshot`, `AIUsage` and
`DeferredDispatch`, one module each in `src/tenant/models/`; the choices
(`TenantPlan`, `StoreVertical`, `SuspendedReason`, `TenantMembershipRole`,
`StaffTokenScope`, `AIProvider`, `AIFeature`) are in `src/tenant/enum.py`, and the cross-field rules
`Tenant.clean()` runs are in `src/tenant/models/tenant_rules.py`. A domain is a bare lowercase host name:
`tenant.validators.validate_store_hostname` runs in the form and in
`save()`, because routing matches the text exactly.

Entry points: `src/tenant/urls.py` (`/api/v1/tenant/resolve`, the
gateway's `/api/v1/tenant/ai-usage` and memberships, on every host),
`src/tenant/ai_usage.py` (a store's AI token usage, the one record the
gateway's monthly budget check reads, and `resets_at`, when the month's
budget renews), `src/tenant/urls_public.py`,
`src/tenant/middleware.py`, `src/tenant/auth_backends.py`
(`PlatformStaffBackend`), `src/tenant/api_tokens.py` (`StaffBearer`
tokens), `src/tenant/membership.py` (`is_store_staff`, `bound_tenant`),
`src/tenant/role_scopes.py`, `src/tenant/credentials.py` (per-store
secrets, Fernet-encrypted at rest, no platform-wide fallback for money or
secrets), `src/tenant/provisioning.py`, `src/tenant/lifecycle.py`,
`src/tenant/billing.py`, `src/tenant/cache.py` (`make_tenant_key`,
`tenant_resolve_key`), `src/tenant/celery.py` (`TenantTask`,
`run_for_all_tenants`, `dispatch_on_commit`), `src/tenant/tasks.py`
(the beat fan-outs, a carrier's own and the blog videos' excepted: those
are in their app's `tasks.py` under their `tenant.tasks.fanout_*` names; the health monitor
and the scheduled backup, which alert the operators through
`src/tenant/emails.py`), `src/tenant/features.py` (`STORE_FEATURES`, the
store feature table) and `src/tenant/customer_accounts.py` (a store
without customer accounts).

Read a per-store field through `tenant.membership.bound_tenant()`, never
`connection.tenant`: under `schema_context` that is a bare `FakeTenant`
with no fields, and `bound_tenant` returns the real row.

Read `docs/api-staff-identity.md`, `docs/secret-encryption.md`,
`docs/deferred-dispatch.md` and `docs/store-features.md`.

### `scheduler/`

The periodic schedule's state. `CELERY_BEAT_SCHEDULE` in
`src/settings/schedule.py` is the whole schedule; `PeriodicTask` holds only state
(enabled, last run, run count), and `scheduler.beat.CodeOwnedScheduler`
(`src/scheduler/beat.py`) reads the settings and deletes any row they do
not declare. Read `docs/scheduler.md`.

### `releases/`

Live release metadata (`Release`) and bilingual What's New entries
(`WhatsNewEntry`, parler-translated) stored in the `public` schema. Entry
points: `src/releases/schema.py` (JSON Schema generator and `whats_new_schema`
management command writing `whats-new/entry.schema.json`),
`src/releases/sync.py` (`PUT /api/v1/internal/releases/sync`, served before
tenant resolution by `tenant.internal.InternalRoutesMiddleware`), and
`src/releases/visibility.py` (`visible_entries`, `unread_count`). Read
`docs/whats-new.md`.

### `country/`, `region/`

`Country` and `Region`: reference rows shared by every store, seeded from
`src/country/seed_data.py` and `src/region/seed_data.py`. They have no doc
of their own; `docs/order/creation-address.md` (section 3.3) has the delivery-address
rules that read them, and Greece's ISO 3166-2 regions and postcode prefixes
(`src/region/data/greece.py`).

### `devtools/`

No models. `ModelFactory` and `CustomDjangoModelFactory`
(`src/devtools/factories.py`), the typed bases of the model factories; the demo store's
data (`src/devtools/demo_store/` and the other `demo_*` modules); the
staging anonymiser (`src/devtools/anonymise/`); the seed commands. Read
`docs/testing.md` and `docs/staging-anonymise.md`.

## Apps in both lists

### `user/`

`UserAccount` (`AUTH_USER_MODEL`): the public schema holds platform staff
and each store's schema holds its customers. Also `UserAddress`,
`UserSubscription`, `SubscriptionTopic`, `UserDataExport`,
`PhotoRemoval` and `LoginToken` (which session an API token was given to). Services are a package (`src/user/services/`, with
the data export and account deletion in `src/user/services/gdpr.py` and the
removal of profile photos in `src/user/services/photo_removal.py`; read
`docs/gdpr-erasure.md`). `manage.py remove_orphaned_profile_photos` lists or
removes the photos no account shows.
Authentication is django-allauth
headless, mounted at `_allauth/` in `src/urls/__init__.py`; read
`docs/allauth-schema.md`.

### `emails/`

Every email the platform sends. An email is an `EmailType` declared by
its app (`src/order/emails/`, `src/user/emails.py` and the other
`emails` modules) and sent only through `send_email`
(`src/emails/send.py`). Models: `EmailSwitch` (a store switches a type
off), `EmailOptOut`, `EmailLog`, `EmailEvent` and `EmailSuppression`.
Also the admin preview (`src/emails/preview.py`), the Resend webhook
(`src/emails/webhooks.py`) and the store's own inboxes on the suppression
list (`src/emails/inboxes.py`, `src/emails/inbox_check.py`, its two types
in `src/emails/emails.py`, the operators' notice in `src/tenant/emails.py`). Read `docs/emails/index.md`.

### `admin/`

No models. The Unfold admin: `MyAdminSite` (`src/admin/admin.py`, the
store admin), `PlatformAdminSite` (`src/admin/platform_site.py`, the
control plane), `BaseModelAdmin` (`src/admin/base.py`), the dashboards
(`src/admin/dashboard/`), the sidebar (`src/admin/navigation.py`) and the
reports (`src/admin/reports.py`, `src/admin/turnover.py`,
`src/admin/turnover_receipts.py`, `src/admin/profit.py`). Read `docs/turnover-report.md` and
`docs/profit-report.md`; the cross-service view is
`grooveshop-docs/src/dev/django/admin.md`.

## Store apps (each store's schema)

### `product/`

The catalogue. Models under `src/product/models/`: `Product`,
`ProductCategory` (MPTT), `ProductImage`, `ProductCategoryImage`, `Brand`,
`Manufacturer` (who makes a product, `docs/api/products.md`),
`Attribute`, `AttributeValue`, `ProductAttribute`, `ProductVariantGroup`,
`ProductReview`, `ReviewAnswer`, `ProductFavourite`, `ProductAlert`, `ProductRelation`,
`ProductHighlight`, `ProductPriceSpell`, `ProductOfferSpell`, `CatalogueJob`,
`CatalogueImport`, `CatalogueImportRow`, `CatalogueImportName` and
`CatalogueImportPicture`. Views under
`src/product/views/`, one module per model; the admin is the package
`src/product/admin/`, one module per model admin (the report page of a
product's stock movements is `stock_history.py`). Pricing is a package
(`src/product/pricing/`); `src/product/tasks.py` holds the product alerts
and the price-record reconciliation; `src/product/services.py` the catalogue
writes the admin's actions call (the bulk discount, the duplicate as draft);
`src/product/news.py` what shoppers are told of when a product returns to sale;
`src/product/review_answers.py` every write of the store's answer to a review
(`docs/review-answers.md`). The stock quantity is a column on
`Product`, but stock is reserved and released in `src/order/inventory/reservations.py`
(`StockReservations`) and sold or restocked in `src/order/inventory/stock.py`.
`src/product/catalogue/` writes the catalogue to a file, and creates and
changes products from one, their pictures included, and takes such an import back.
It also reads the export of a WooCommerce shop (`docs/catalogue-woocommerce.md`).
Read `docs/product-pricing.md`, `docs/api/products.md` and
`docs/catalogue-files.md`.

### `order/`

Orders, payments, refunds, tax documents and stock. **Read
`docs/order/index.md` first**: it says which file of the order reference
covers what you are changing. Models under `src/order/models/`: `Order`,
`OrderItem`, `OrderHistory`, `OrderItemHistory`, `OrderAttribution`,
`OrderLegalAcceptance`, `OrderVatLine`, `PaymentTransaction`,
`PendingPaymentFee`, `RefundAttempt`, `RefundNotification`,
`ChargebackDecision`, `CreditAllocation`, `Invoice`, `InvoiceCounter`,
`RetailCredit`, `CreditCounter`, `ReturnReceipt`, `ReturnCounter`,
`StockReservation`, `StockLog`, `Expense`,
`OrderWithdrawal`, `OrderWithdrawalItem` and `VivaWebhookEvent`.

Entry points: `src/order/checkout/service.py` (`CheckoutService`: order
creation; beside it `validation.py` (`CheckoutValidation`: the cart and the
shipping address), `order_fields.py` (`CheckoutOrderFields`: what an order is
seeded with), `agent_checkout.py` (`AgentCheckout`), `same_checkout.py`
(`SameCheckout`: resuming a repeated checkout), `stock_consumption.py`
(`CheckoutStockConsumption`) and `legal_acceptance.py`),
`src/order/payments/start.py` (`PaymentStartService`: whether a payment may
start for an order, and opening its hosted checkout session),
`src/order/payments/service.py` (`PaymentSettlementService`: the Stripe
settlement handlers and the one rule that settles a paid event),
`src/order/payments/payment_poll.py` (`PaymentPollService`: polling the
provider), `src/order/payments/offline_settlement.py`
(`OfflineSettlementService`: cash-on-delivery and bank-transfer settlement),
`src/order/payments/cash_not_received.py` (the orders whose cash on delivery is
overdue, every courier's, `docs/order/other-couriers-cash.md`),
`src/order/payments/payment_review.py` (`PaymentReviewService`: a payment
after a cancel, of the wrong amount or with no order),
`src/order/lifecycle/tracking.py` (`add_tracking_info`),
`src/order/lifecycle/pay_way_change.py` (how a placed order is paid, changed by
staff, `docs/order/pay-way-change.md`),
`src/order/lifecycle/next_steps.py` (an order's next step forward and what it
sets off, for the order's page and an AI app),
`src/order/lifecycle/kept_goods.py` (the sale of an order that closed unpaid, or whose
payment all went back, put back when its customer kept the goods, `docs/order/kept-goods.md`; `src/order/accounting/cancel_claim.py` keeps it
and a cancel in myDATA apart),
`src/order/lifecycle/service.py` (`OrderLifecycleService`: the status
machine, its `ALLOWED_TRANSITIONS`, the confirmation and the lookups; beside
it `cancel.py` (`OrderCancellation`), `shipment_cancel.py`
(`ShipmentCancellation`: asking the courier and recording its answer) and
`reorder.py` (`OrderReorder`)),
`src/order/refunds/service.py` (`RefundService.refund_order`: the one way a
refund is made; beside it `claim.py` (`RefundClaim`: what is asked against what
is left), `claim_allocation.py` (`RefundClaimAllocation`: its place on the
receipt's VAT rates), `resume.py` (`RefundResume`: repeating a pending
refund), `payout.py` (`RefundPayout`: the provider, gift cards and points) and
`booking.py` (`RefundBooking`: the ledger row, also for a refund a provider
reports)),
`src/order/checkout/quote.py` (`OrderQuoteService`: the
checkout quote, which is the one total; the free-shipping basis is
`threshold_value` in `quote_types.py`, the shipping price is
`shipping_quote.py` (`ShippingQuote`) and the pay-way fee is
`pay_way_quote.py` (`PayWayQuote`)),
`src/order/inventory/stock.py` (`StockManager`: locking products, selling and restocking)
and `src/order/inventory/reservations.py` (`StockReservations`: the holds),
`src/order/payments/provider.py` (the provider contract),
`src/order/payments/stripe_provider.py` and `viva_provider.py` (the providers),
`src/order/payments/payment.py` (the registry),
`src/order/payments/payment_ledger.py` (`PaymentLedger`, the reads),
`src/order/payments/ledger_entries.py` (`LedgerEntries`, the writes),
`src/order/payments/overcharge.py` and `stored_value.py`,
`src/order/withdrawals/service.py` (`WithdrawalService`: the EU withdrawal
function, [`docs/order/withdrawal.md`](order/withdrawal.md)),
`src/order/signals/handlers.py` (the side effects of a change),
`src/order/webhooks/` (the Stripe receivers and the Viva webhook),
`src/order/tasks/`, `src/order/emails/`, `src/order/communications/notifications.py`
(live toasts), `src/order/communications/email_claim.py` (which task sends an
order's email), `src/order/accounting/mydata/` and `src/order/views/`. The
admin is the package `src/order/admin/`, one module per model admin (its
forms in `forms.py`); `OrderAdmin` (`order.py`) is composed of mixins, one
per concern: displays, status, payment and fiscal actions, each with the
`has_<permission>_permission` methods its actions name (one that two mixins
use, `has_restock_permission`, sits with the shared helpers), over the shared
helpers in `order_helpers.py`, with its list filters and inlines in
`order_filters.py` and `order_inlines.py`. The refund and restock the order
and the withdrawal admin both run are `return_refund.py`.

### `cart/`

`Cart`, `CartItem`, `CartAttribution` and `CheckoutVisit` (`src/cart/models/`),
`src/cart/services.py`, what `cart/item` writes a cart's lines with and its
rules (`src/cart/lines.py`; the merge, "order again", a paid order and staff
write lines by rules of their own), the guest and customer cart API under
`src/cart/views/`, the agent's cart token (`src/cart/agent_token.py`) and
the guest-cart cleanup tasks (`src/cart/tasks.py`). Who is reminded of a
checkout they left, and when, is `src/cart/checkout_reminder.py`; the email that
tells a guest of their consent before it is `src/cart/consent_notice.py`, and what
the email log says of that one `src/cart/notice_log.py`
(`docs/order/emails-and-notifications.md` §6.8).
Read `docs/cart-agent-token.md` for the token,
`docs/order/creation.md` (section 3.0) for `POST /cart/quote`, priced by
`order.checkout.quote`, and `docs/order/creation-records.md` (section
3.4) for the first touch a cart records.

### `blog/`

`BlogPost`, `BlogCategory` (MPTT), `BlogAuthor`, `BlogComment`,
`BlogTag` and `BlogSeries` under `src/blog/models/`, views per model under
`src/blog/views/`. A post may name one series and its place in it, and a
`level`; only the post detail carries `series`, counted over the parts the
caller may see (`src/blog/series_place.py`). A post's quiz and what finishing
it pays are in [`blog-quiz.md`](blog-quiz.md). Indexed in Meilisearch beside the products. Read
`docs/blog-related-posts.md`, and `docs/youtube-videos.md` for the videos a post
describes to a search engine (`src/blog/videos.py`).
A category's `icon` is one of the page
builder's icons, checked against the store's catalogue (`src/blog/icons.py`,
`docs/builder/icons.md`). A category's translations also hold the SEO
set (`seo_title`, `seo_description`, `seo_keywords`) and two rich texts,
`intro_text` (above the category's posts) and `footer_text` (below them),
served on the detail only: a list and every embedded category carry `name`
and `description` (`LIST_TRANSLATED_FIELDS` in
`src/blog/serializers/category.py`). The plain `description` stays the short
text other surfaces use. Neither the category nor the product category
is indexed in Meilisearch.

### `promotion/`, `giftcard/`, `b2b/`

- `promotion/`: read [`docs/promotions.md`](promotions.md) before changing what
  a cart gets. `Promotion`, `PromotionCode`, `PromotionRedemption`,
  `CartPromotionCode` and `OfferPeriod` (what each promotion offered, from one
  moment to another: [`docs/offered-prices.md`](offered-prices.md)); the rules are evaluated in the `src/promotion/engine/`
  package (`PromotionEngine` in `engine/evaluation.py`, one module per
  seam), and the services that call it are `src/promotion/coupons.py`,
  `src/promotion/coupon_picker.py` and `src/promotion/product_offers.py`.
- `giftcard/`: `GiftCard`, `GiftCardPurchase`, `GiftCardTransaction` (the
  ledger), `GiftCardPause` and `GiftCardWithdrawal`; the rules are in
  `src/giftcard/services.py`, how much staff may issue in
  `src/giftcard/staff_limits.py`, an address that refuses a card's email in
  `src/giftcard/delivery.py`, the disputes of a purchase's payment
  (`GiftCardDispute`) in `src/giftcard/disputes.py`, and a purchase's withdrawal
  in `src/giftcard/withdrawals.py`
  ([`docs/order/withdrawal.md`](order/withdrawal.md) §7.6).
- `b2b/`: `BusinessProfile`, `CustomerGroup` and `PriceListItem`; VIES
  validation in `src/b2b/vies.py`, the rest in `src/b2b/services.py`.

Each is behind a store feature: read `docs/store-features.md`. The
cross-service views are `grooveshop-docs/src/dev/flows/promotions-and-gift-cards.md` and
`grooveshop-docs/src/dev/flows/b2b.md`.

### `loyalty/`

`LoyaltyTier` (translatable), `PointsTransaction`, `LoyaltyPause`, `ReadingStreak`, and for
referral rewards `ReferralCode`, `Referral` and `ReferralReward`.
`src/loyalty/services.py` awards and reverses points,
`src/loyalty/reversals.py` reads and describes points taken back for an order,
`src/loyalty/referrals.py` pays a customer and the friend they invited
([`docs/loyalty-referrals.md`](loyalty-referrals.md)),
`src/loyalty/reading.py` records reading days and awards streak bonuses
([`docs/store-features.md`](store-features.md#daily-reading)),
`src/loyalty/signals.py` reacts to order events and signups, and
`src/loyalty/tasks.py` expires points. The cross-service view is
`grooveshop-docs/src/dev/flows/loyalty.md`.

### `shipping/`, `shipping_acs/`, `shipping_boxnow/`

- `shipping/`: the carrier abstraction (`src/shipping/interfaces.py`),
  `ShippingProvider`, the per-store `ShippingZone` (where the store
  delivers: a whole country or some regions, `src/shipping/models/zone.py`,
  resolved by `src/shipping/zones.py`) and its `ShippingRate` table
  (`src/shipping/models/rate.py`: the only source of a shipping price,
  availability and weight cap), the carrier dispatcher `ShippingService`
  (`src/shipping/services.py`), `ShippingRates` (`src/shipping/rates.py`:
  the offers, the availability gate and the price), `ShippingPolicy`
  (`src/shipping/policy.py`: where the store ships, free shipping and the
  "shipping from" estimates), the pickup point address lookup
  (`src/shipping/pickup_points.py`), the one lock order for an order and its
  shipment (`src/shipping/locks.py`), the HTTP session and retry rule
  both carrier clients send through (`src/shipping/carrier_http.py`),
  which parcel an order follows (`src/shipping/followed_parcel.py`) and what a
  courier's report does to it (`src/shipping/parcel_reports.py`,
  `docs/order/replaced-parcel.md`), the purge a carrier credential change
  queues and the order that catches up with its parcel (`src/shipping/tasks.py`)
  and the operational alerts (`src/shipping/alerts.py`). Read
  `docs/order/shipping.md` and `docs/order/shipping-zones.md`.
- `shipping_acs/`: `AcsShipment`, `AcsPickupList`, `AcsPickupListRun`,
  `AcsCodPayout`, `AcsStation`, `AcsTrackingEvent`, `AcsApiCall`,
  `AcsVoucherHold` and `AcsUnrecognisedVoucher`; the HTTP client
  (`src/shipping_acs/client.py`), the service classes of
  `src/shipping_acs/services/` (one per concern: `AcsVoucherMinting`,
  `AcsMintClaims`, `AcsVoucherRepairs`, `AcsUnrecognisedVouchers`,
  `AcsPickupLists`, `AcsTracking`, `AcsOrderStatus`, `AcsStations`,
  `AcsDocuments`, `AcsCod`), the tasks with their per-store
  fan-outs (`src/shipping_acs/tasks/`: `vouchers`, `tracking`, `cod`,
  `maintenance`, `fanout`, each imported by the package for Celery), the
  admins (`src/shipping_acs/admin/`, one module per model group), the
  carrier adapter (`src/shipping_acs/carrier.py`, delegating to
  `live_quote.py`, `privacy.py`, `shipment_rows.py` and
  `attention_rows.py`) and the demo shipment (`src/shipping_acs/demo.py`).
  Read `docs/order/shipping-acs.md` and `docs/acs-debugging.md`.
- `shipping_boxnow/`: `BoxNowShipment`, `BoxNowLocker` and
  `BoxNowParcelEvent`; the client, the service classes of
  `src/shipping_boxnow/services/` (one per concern), the tasks with their
  per-store fan-outs, the demo shipment (`src/shipping_boxnow/demo.py`)
  and the webhook (`src/shipping_boxnow/views/webhook.py`, routed by
  `src/shipping_boxnow/webhook_urls.py`). Read
  `docs/order/shipping-boxnow.md`.

The import contracts keep the two carrier apps from importing each other
("shipping_acs does not import shipping_boxnow" and its mirror in
`pyproject.toml`), and "a carrier app is reached only through shipping"
lists the imports that still break that rule.

### `pay_way/`, `vat/`, `tag/`, `contact/`

- `pay_way/`: `PayWay` (a store's payment methods, with
  `PayWayShippingExclusion`) and `src/pay_way/services.py`. Read
  `docs/order/payments.md`.
- `vat/`: `Vat`, the VAT rates. A rate edit re-prices the rate's products
  and an order keeps the rate of each of its lines, so read
  `docs/product-pricing.md` before touching VAT rates, and
  `docs/order/creation-records.md` (section 3.5) for VAT on an order.
- `tag/`: `Tag` and `TaggedItem` (generic tagging through `TaggedModel`).
  It has no doc of its own.
- `contact/`: `Contact`, `ContactAttachment` and `Feedback`, with the
  attachment scan and the retention sweeps in `src/contact/tasks.py`. Read
  `AGENTS.md` ("Celery": the tasks and data retention); the retention
  table is `grooveshop-docs/src/dev/operations/data-retention.md`.

### `page_config/`

Translatable `ContentPage` (policies, FAQ, information pages; indexed in
Meilisearch via `ContentPageTranslation`) and the
legal documents: the platform's texts in Greek and English
(`src/page_config/legal_texts.py`), their rollout to existing stores
(`LEGAL_TEXT_UPDATES` in `src/page_config/legal_documents.py`, which never
overwrites a merchant's edit: a rewrite is offered in the store's update
review), the guard (`src/page_config/legal_guard.py`) and the version each
order accepted (`LegalDocumentVersion`), whose hash a checkout legal page is
served with (`contentHashes`). Both the page and the order use `served_text`
to fill in the generated blocks from `src/page_config/legal_disclosures.py`.
These describe the seller, the cookie table, the data recipients (including
YouTube while a text embeds a video), checkout reminders, daily reading
rewards, the email log and how long answers to a form are kept.
The admin saves a page
only over the version its form showed (`src/page_config/forms.py`): when a
platform update or a colleague changed the page's own fields or that
language's text since, the save is refused, what was typed stays in the
form, and marking an update reviewed from a list opened before the release
that brought a newer one is refused too. Pages and menus are the page builder's. Read
`docs/order/creation-records.md` (section 3.6) for the acceptance an order
records; the content pages have no doc of their own.

### `texts/`

Store-edited storefront wording: `TextOverride`, the store admin's text
editor (`src/texts/editor.py`) and the public read of the overrides. The
catalogue and the syntax check are the storefront's. Read
`docs/store-texts.md`.

### `builder/`

The storefront page builder: `BuilderDocument` (theme, section groups,
templates, pages, each with a draft), immutable `BuilderVersion` and
`BuilderRelease`, `BuilderScheduledPublish`, `BuilderPreviewLink`, the
derived `BuilderReference` and `BuilderPageText` indexes
(`src/builder/page_text.py`), store brain retrieval (`src/builder/brain.py`,
`docs/builder/brain.md`), the media library (`MediaAsset`) and the
store's `BrandGuide` (`src/builder/brand_guide.py`,
`docs/builder/brand-guide.md`).
It serves the staff API and the public read of the current release
(`src/builder/views/`, one module per resource); the writes go through
`src/builder/services/` and `src/builder/brand_guide.py`. The block
catalogue is the storefront's. Read `docs/builder/index.md`.

### `forms/`

`FormAnswer`: what visitors answered to the forms a store makes in the page
builder. A form itself is part of a page's document
(`src/builder/forms.py` reads it); `src/forms/answering.py` checks an answer
against the released page and is the only writer. The store is mailed
(`src/forms/emails.py`), reads them in its admin and keeps them for
`FORM_ANSWERS_RETENTION_DAYS` (`src/forms/tasks.py`). Read `docs/builder/forms.md`.

### `recommendation/`

`RecommendationSlot`, `RecommendationCandidate` and `RecommendationEvent`;
the engine (`src/recommendation/engine.py`) and its strategies
(`src/recommendation/strategies/`). Read `docs/recommendations-engine.md`.

### `notification/`

`Notification` and `NotificationUser`, written once per dispatch by
`src/notification/services.py` (`dispatch_key`) and pushed once
(`pushed_at`, `src/notification/tasks.py`), the Channels consumer
(`src/notification/consumers.py`), the per-user group names and the
send to them, bounded by `NOTIFICATION_PUSH_TIMEOUT_SECONDS`
(`src/notification/groups.py`), and the single-use WebSocket ticket
endpoint (`src/notification/views/websocket.py`). Web push to a customer's
own devices: `PushSubscription`, its routes
(`src/notification/views/push.py`), the device rules
(`src/notification/devices.py`) and the sending
(`src/notification/web_push.py`); read `docs/web-push.md`. Read `AGENTS.md`
("WebSocket / Real-time"), and
`docs/order/emails-and-notifications.md` (section 6.4) for the order
toasts.

### `agent/`

Model: `AgentOrderEvent` (`src/agent/models.py`), the order events Django
owes the agent gateway: a row per event of an order an agent placed,
delivered by `src/agent/outbox.py` and retried by a per-store sweep
(`src/agent/tasks.py`); read `docs/agent-order-events.md`. Also the `/api/v1/agent/*` surface that the agent gateway calls: the
internal-token-gated gateway routes (no OAuth, `X-Internal-Token`,
`src/agent/views.py`: `/api/v1/agent/internal/order/<uuid>` and
`/api/v1/agent/internal/brand-guide`), and the OAuth-scoped routes —
the shopper tools (`src/agent/views.py`, behind the
gateway's `/mcp`, with the store's own issuer and customers) and the
read-only store-admin tools (`src/agent/staff_views.py`, `/agent/staff/*`
behind `/mcp/admin`), and the reads and writes a staff member's AI app
may make there: the action registry (`src/agent/actions/`,
`/agent/staff/actions`; a read runs at `.../actions/<name>/read` and
records nothing), each write recorded as an `AgentChange`, and a
tier B or C action proposed for the person to confirm in their own signed-in
admin (`src/agent/admin.py`, `src/agent/actions/proposals.py`; the AI app
reads how it ended at `/agent/staff/proposals/<id>`); read
`docs/agent-actions.md`. Django is the OAuth 2.1
authorization server through `allauth.idp`. Staff tokens come from the
platform's staff issuer on `STAFF_CONNECT_HOST` (`src/agent/staff.py`,
`src/agent/staff_connect.py`, `agent.urls_connect`): `allauth.idp.oidc`
is in `SHARED_APPS` too, so staff tokens live in `public` and customers'
tokens in each store's schema. A refused `resource` at either issuer's
token endpoint is allauth's `invalid_target`, one with a query component
included. The staff issuer requires the `resource` on the token request
too, as MCP clients send it, except on a refresh, which without one keeps
the store its grant was connected to and naming another is still
`invalid_target`. The OAuth surface has no doc in this repository; the cross-service views are
`grooveshop-docs/src/dev/flows/agentic-commerce.md` and
`grooveshop-docs/src/dev/flows/staff-mcp.md`.

### `search/`, `meili/`

`meili/` is the Meilisearch layer: `IndexMixin` with a `MeiliMeta` inner
class (`src/meili/models.py`), the client (`src/meili/_client.py`), the
index and delete tasks and the daily index sync (`src/meili/tasks.py`) and the management
commands. `search/` is the product-facing side: the product and blog
search views (`src/search/views/`: `blog`, `product`, `click`, `report`,
`trending`; query-string parsing in `src/search/params.py`, what a request
tells the analytics middleware in `src/search/analytics.py`), Greeklish transliteration
(`src/search/transliteration.py`) and the `SearchQuery` / `SearchClick`
analytics. Read `docs/api/search.md` and the files under `docs/search/`.

### `meta_capi/`

Meta Conversions API: `MetaCapiEventLog`, the receivers on order and
registration events (`src/meta_capi/signals.py`) and the tasks that post
the events (`src/meta_capi/tasks.py`), each event once: its id is fixed
before a task can run again (`src/meta_capi/services.py`) and the check and
the send hold an advisory lock on it. ViewContent and AddToCart come from the
storefront's requests (`src/meta_capi/browse.py`): read
`docs/meta-capi-browse-events.md`. The cross-service view is
`grooveshop-docs/src/dev/flows/analytics-and-consent.md`.

### `ga4_mp/`

Google Analytics 4 Measurement Protocol: `Ga4MpEventLog` (one row per
order), the shared purchase figures (`src/ga4_mp/figures.py`, also served as
`analyticsPurchase` on `OrderDetailSerializer`), the receivers on `order_paid`
(placed online) and `order_created` (placed offline) (`src/ga4_mp/signals.py`), and the
tasks that post the order's `purchase` and purge expired logs
(`src/ga4_mp/tasks.py`). Read `docs/ga4-measurement-protocol.md`.

### `google_ads_dm/`

Google Ads through the Data Manager API: `GoogleAdsDmEventLog` (one row per
order), the receivers on `order_paid` (placed online) and `order_created` (placed
offline) (`src/google_ads_dm/signals.py`), and the tasks that ingest the order's
purchase and purge expired logs (`src/google_ads_dm/tasks.py`); how an answer
and a final failure are recorded on a row, shared with `ga4_mp`, is
`src/core/order_event_log.py`. Read `docs/google-ads-data-manager.md`.

### `indexnow/`

IndexNow notifications to search engines: the receivers
(`src/indexnow/signals.py`: products, posts and redirects,
`src/indexnow/categories.py`, and `src/indexnow/releases.py`: the page
builder's pages) queue a public page that changed as a `PendingUrl` row, and `submit_pending_urls`
(`src/indexnow/tasks.py`) sends one POST per store. Read
`docs/indexnow.md`.

### `newsletter/`

A store's newsletter campaigns: `NewsletterCampaign` (translated texts, its
topic), `CampaignRecipient`, the message as blocks (`src/newsletter/blocks.py`, edited by `src/newsletter/editor.py`), the campaign mail type
(`src/newsletter/emails.py`), what it holds when rendered
(`src/newsletter/mail.py`), who may be mailed (`src/newsletter/audience.py`) and which part of the topic a
campaign is for (`src/newsletter/part.py`), the
campaign's states (`src/newsletter/sending.py`) and its batches
(`src/newsletter/batches.py`), one run of the sender
(`src/newsletter/delivery.py`) and the day's limit (`src/newsletter/daily.py`), what the provider reports back
(`src/newsletter/outcomes.py`), what a campaign brought (`src/newsletter/report.py`) and the admin's writing, preview, test and Send pages
(`src/newsletter/admin.py`). Read
`docs/newsletter.md`.

### `redirects/`

A store's redirects from old addresses to new ones (`Redirect`): the address
rules the storefront shares (`src/redirects/paths.py`), the checks on what
staff write (`src/redirects/addresses.py`), the writer that keeps them free of
loops and chains (`src/redirects/services.py`), the admin with its pasted
import, and the public map the storefront reads. Read `docs/redirects.md`.

### `videos/`

The YouTube videos any text of the store embeds: which ones
(`src/videos/texts.py`, over every `RichTextField` and the page builder's
documents), whether each is Made For Kids (`EmbeddedVideo`) and its public
details (`YouTubeVideo`), looked up when a text is saved and every day
(`src/videos/youtube.py`, `src/videos/tasks.py`), and the `embeddedVideos` of
every answer that carries a text (`src/videos/serializers.py`). Read
`docs/youtube-videos.md`.

## Payments have no app

Stripe is dj-stripe (`djstripe` in `TENANT_APPS`, its webhook under
`stripe/` in `src/urls/__init__.py`, its receivers in
`src/order/webhooks/stripe/`, one module per concern). Viva Wallet is
`src/order/webhooks/viva/` (entry point `endpoint.py`) and `src/order/payments/payment_events.py`. Both
read their credentials from the `Tenant` row through
`src/tenant/credentials.py`. Read `docs/order/payments.md`, and
`docs/order/payments-viva.md` for Viva.
