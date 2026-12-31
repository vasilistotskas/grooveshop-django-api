# Store features

What a store can switch on or off, and how a client learns the answer.
Source: `src/tenant/features.py` (`STORE_FEATURES`, `feature_on`,
`effective_features`), `src/tenant/permissions.py` (the gates),
`src/tenant/serializers.py` (`StoreFeaturesSerializer`), `src/admin/features.py`
(the admin's registry), `src/admin/mixins.py` (`FeatureGatedModelAdmin`,
`FeatureInline`), `src/admin/navigation.py`; for customer accounts also
`src/tenant/customer_accounts.py`, `src/tenant/middleware.py`
(`CustomerAccountsMiddleware`) and `src/urls/__init__.py`
(`CUSTOMER_IDENTITY_VIEWS`). The code wins over this page.

## The rule

A feature is **on** when its plan flag on `Tenant` (if it has one) and
every store setting it needs are on. `STORE_FEATURES` names the same
permission classes that answer 404 for the feature, so what
`TenantConfig.features` tells a client can never disagree with what the
API serves. A client reads `features` and nothing else: it never combines
a plan flag with a setting, copies a setting's default, or keeps a
fallback for a setting it could not fetch.

- Off is a bare **404**, indistinguishable from a route that was never
  registered. Each refusal is logged as `feature_gate:refused`
  (`tenant.permissions.log_refusal`), with the `gate`, `switch`, `route`
  and `method`, and what the API can verify of the caller: `caller`
  (`gateway` for the agent gateway's secret, `storefront` for the
  storefront server's, which it sends on every call: the call came through
  our server, not necessarily from a page of ours, since a visitor or a
  script calling a route the server forwards reads the same; else
  `unverified`), `edge` (`true` when the request carried the proof that it
  came through our Cloudflare) and `client_hash` (a keyed hash of
  `client_ip_or_peer`, an IPv6 address by its /64, to count distinct
  clients by; never the address). `edge: false` means no proof reached
  Django, not that the call came from inside the cluster: a storefront
  route cached without `varies` drops the visitor's headers, a request
  through another Cloudflare zone carries no proof, and staging holds no
  `ORIGIN_VERIFY_SECRET`, so it is always `false` there. Without the proof
  the hash is of the peer Traefik saw or of the calling pod, so on staging
  one visitor through two Cloudflare nodes has two hashes. The
  `GrooveShopFeatureGateRefused` alert in grooveshop-infrastructure reads
  this line.
- The platform host is not a store: `effective_features` is all `false`
  there, and the gates never refuse (`feature_on` answers as the gates do).
- A dependency is expressed by listing the parent's gates in the child's
  entry (`account_reviews` lists `IsCustomerAccountsEnabled`,
  `IsProductReviewsEnabled` and its own switch), so one table row carries
  the whole chain. A view gates a feature through
  `tenant.features.feature_gates(name)`, never by naming the classes, and a
  service or job asks `feature_on(name)`, so a dependency added to a row is
  refused everywhere the feature is served.
- Server code reads a store setting only through
  `core.store_settings.store_setting` (or `store_settings` for several at
  once). A store with no row for a setting reads the value it is declared
  with in `settings.EXTRA_SETTINGS_DEFAULTS`, so that table is the one place
  a default lives, including whether a gate fails open or closed. An
  undeclared name raises. `GET /api/v1/settings/public` returns every public
  key resolved the same way, so a client has no default of its own to keep.
  Those keys are store VALUES only: no feature or preference switch is
  public (`PUBLIC_SETTING_KEYS`, enforced by
  `tests/integration/core/test_settings_public_api.py`), so a client reads
  a switch from `TenantConfig` and nowhere else. Two values there are derived,
  not stored: `withdrawalPeriodDays`, the period an order placed now records
  (`core.withdrawal_period.withdrawal_period_days` over
  `RETURN_WINDOW_DAYS`), so the storefront states it without a copy of the
  rule; and `withdrawalTakesGiftCards`, whether the withdrawal form asks for an
  order or a gift card purchase (`tenant.features.withdrawal_takes_gift_cards`:
  gift cards are on, or the store has a paid gift card purchase). The switch
  alone would hide the right from buyers of a store that stopped selling cards.
- A store value with structure (`ANNOUNCEMENT_BAR`, `AUTH_PANEL`,
  `FUNDING_BANNER`, `STORE_OFFICES`, `BUSINESS_HOURS`) is a serializer in
  `src/core/store_setting_shapes.py`, registered in `STRUCTURED_SETTINGS`. That
  one class validates the admin's save (the `"validator"` path on the
  declaration is a one-line call to `is_valid_structured`), is the schema of
  the typed key `GET /settings/public` serves next to the string map
  (`announcementBar`, `authPanel`, `fundingBanner`, `storeOffices`,
  `businessHours`; `null`, or `[]` for offices, is nothing configured), and
  produces the value served. It is strict: an unknown key, a wrong type
  (`"true"`, `5` for text) and a snake_case key are refused, and the stored
  keys are camelCase, as served. A stored value that is not its shape fails
  the request (500 `settings_unavailable`), never served as something else:
  the admin refuses it at save, a shape change ships with a data migration of
  the stored values, and `manage.py check_store_settings` (PreSync, after
  `migrate_schemas`) fails the deploy when any store holds a value its
  declared validator refuses. A new structured setting is a serializer, a
  registry row, a field on `PublicSettingsSerializer` and an example in
  `tests/integration/core/test_public_settings_typed.py`; the storefront
  generates its parser from `schema.yml` and writes none.
- A `"validator"` path is data: `sync_setting_metadata`
  (`src/tenant/settings_metadata.py`) writes it into every store's row during
  the PreSync `migrate_schemas`, before the new image rolls, and
  django-extra-settings imports it on each save, raising `ValueError` when it
  cannot. So a NEW validator function ships one release before its path is
  attached: release N adds the function, release N+1 (once N runs in
  production) names it on the declaration. Attaching it in the release that
  adds it fails every save of that setting on the old pods until the rollout
  ends. A path never moves once attached (it lives in a module named for the
  purpose, like `loyalty.setting_validators`). A plain number's is in
  `core.setting_validators`; `tests/unit/core/test_setting_validators.py` fails
  for a number setting declared without one.
- What a shop owner reads about a setting is declared beside its default
  (`subject`, `label`, `help`, `unit`, `none`, `choices`, `example`; the head
  of `src/settings/store_settings.py` says what each is), in English with its
  Greek in the catalogue, and is read by `admin.setting_texts`. The library
  ignores those keys, so none of it reaches a store's row (`description` is
  empty) and a text changes with its release. Write the text from the code that
  READS the setting, and state the range its validator accepts and what it costs
  to get wrong: a tax duty, money, a deletion, a customer's consent.
  `tests/unit/admin/test_setting_texts.py` fails for a setting without a name,
  a text or a subject in both languages.
- Every other public setting is also served typed, in `values` (a key per
  setting, e.g. `giftCardMinAmount: number`, `returnWindowDays: integer`,
  `storeGeoLat: number | null`) in the type its entry in
  `EXTRA_SETTINGS_DEFAULTS` declares: `PublicValuesSerializer` is built from
  `PUBLIC_SETTING_KEYS` (in `src/core/store_settings.py`) and `DECLARED_TYPES`, so
  a new public setting gets its typed field by being declared. A type with no
  field there raises at import. Only the exceptions are written down
  (`_FIELD_OVERRIDES`: coordinates, return fees).
- Adding a feature: a permission class, a `STORE_FEATURES` row, a field on
  `StoreFeaturesSerializer` and on the builder's
  `StoreFeatureStatesSerializer`, a regenerated `schema.yml`, and a row in
  `SERVED_BY` in `tests/integration/tenant/test_store_features.py`.
  Removing or loosening a field of `features` is a two-release change,
  storefront first.

## Classification of every `*_ENABLED` setting

Two classes matter to a client:

- **(a) store feature**: something the store offers, with API behaviour
  that must refuse when it is off. Lives in `STORE_FEATURES`.
- **(b) presentation preference**: a UI choice with no API surface.
  Served in `TenantConfig.preferences` (`STORE_PREFERENCES` in
  `src/tenant/features.py`, and the derived `checkout_reminders`), so a client reads it from the tenant payload like
  a feature, never from a settings read that can fail. A switch purges the
  store's pages and the storefront's copy of the payload, as a feature
  switch does.

A third group is read by no client at all: **(s) server-side switch**,
consumed by tasks and integrations.

| Setting | Class | Notes |
|---|---|---|
| `CUSTOMER_ACCOUNTS_ENABLED` | (a) `customer_accounts` | default on. `web_push`, `favourites`, `product_reviews`, `account_reviews`, `blog_comments`, `loyalty` and `wholesale` need it ("Customer accounts" below) |
| `WEB_PUSH_ENABLED` | (a) `web_push` | default off. Needs `customer_accounts`. See [Web push](web-push.md). |
| `PRODUCT_REVIEWS_ENABLED` | (a) `product_reviews` | needs `customer_accounts` |
| `ACCOUNT_REVIEWS_ENABLED` | (a) `account_reviews` | needs `product_reviews` |
| `BLOG_COMMENTS_ENABLED` | (a) `blog_comments` | needs the `blog` plan flag and `customer_accounts` |
| `FAVOURITES_ENABLED` | (a) `favourites` | needs `customer_accounts` and `catalogue` |
| `NEWSLETTER_ENABLED` | (a) `newsletter` | |
| `FEEDBACK_ENABLED` | (a) `feedback` | |
| `LOYALTY_ENABLED` | (a) `loyalty` | needs the `loyalty` plan flag and `customer_accounts` |
| `PROMOTIONS_ENABLED` | (a) `promotions` | needs the `promotions` plan flag |
| `GIFT_CARDS_ENABLED` | (a) `gift_cards` | needs the `gift_cards` plan flag and `catalogue` |
| `B2B_WHOLESALE_ENABLED` | (a) `wholesale` | needs the `b2b` plan flag and `customer_accounts` |
| `PRODUCT_SUGGESTIONS_ENABLED` | (a) `product_suggestions` | needs the `recommendations` plan flag and `catalogue` |
| `PRODUCT_ALERTS_ENABLED` | (a) `product_alerts` | needs `catalogue` |
| `PRICE_HISTORY_ENABLED` | (a) `price_history` | default on: it shows prices the store already published |
| `CONTACT_ATTACHMENTS_ENABLED` | (a) `contact_attachments` | fails closed |
| `CHAT_WIDGET_ENABLED` | (a) `chat_widget` | needs agent commerce, both tiers |
| `CART_ENABLED` | (a) `cart` | needs `catalogue` |
| `STAFF_AI_ACCESS_ENABLED` | (a) `staff_ai_access` | fails closed: off until the store chooses to let its team's AI apps read it, since what they read goes to the app's provider |
| `CATALOGUE_ENABLED` | (a) `catalogue` | `favourites`, `gift_cards`, `product_alerts`, `product_suggestions` and `cart` need it |
| `B2B_INVOICING_ENABLED` | (a) `b2b_invoicing` | no plan flag; refused by order validation (400, `invoicing_disabled`), not a 404 gate |
| `MOBILE_BOTTOM_NAV_ENABLED` | (b) `mobile_bottom_nav` | |
| `STICKY_ADD_TO_CART_ENABLED` | (b) `sticky_add_to_cart` | |
| `CART_DRAWER_SUGGESTIONS_ENABLED` | (b) `cart_drawer_suggestions` | the cart drawer's "finishing touch" suggestions; they also need the `product_suggestions` feature, and the cart page's strip is unaffected |
| `RECENTLY_VIEWED_ENABLED` | (b) `recently_viewed` | history is client-side |
| `PRODUCT_ASSURANCES_ENABLED` | (b) `product_assurances` | the product page's delivery / payment / returns box; each row hides itself without data |
| `DEMO_ACCOUNT_ENABLED` | (b) `demo_account` | demo credentials card on the sign-in page |
| `EXTERNAL_LINKS_NEW_TAB_ENABLED` | (b) `external_links_new_tab` | off by default; rich-text links to another host open in a new tab, the store's own keep the editor's choice |
| `BLOG_COVER_CROP_POSITION` | `TenantConfig.blogCoverCropPosition` | non-boolean presentation choice for blog cover crops (`attention` default, `center`, `entropy`); validated by `tenant.validators.validate_blog_cover_crop_position_setting` |
| `CHECKOUT_ABANDONMENT_REMINDER_HOURS` | (b) `checkout_reminders` | derived, not a switch: true while the list holds a step, the `cart` feature is on and the `cart.checkout_abandoned` email is not switched off (`cart.reminder_switch.reminders_are_sent`, the sender's own rule). The checkout offers a guest the reminder box only then |
| `BLOG_FAQ_FIRST_OPEN_ENABLED` | (b) `blog_faq_first_open` | off by default. When on, the storefront opens only the first answer of the first FAQ block when a blog article loads. |
| `BLOG_READING_AIDS_ENABLED` | (b) `blog_reading_aids` | off by default. When on, the storefront shows a reading-progress bar and a back-to-top button on blog articles. |
| `BLOG_LISTEN_ENABLED` | (b) `blog_listen` | off by default. When on, the storefront offers to read a blog article aloud with the voice of the reader's browser or device. Nothing is sent to the platform; some browsers' voices send the article's text to their maker. |
| `NEWS_SITEMAP_ENABLED` | (b) `news_sitemap` | off by default. Without effect while the blog is off. The tenant response exposes `preferences.newsSitemap` for the storefront to control the Google News sitemap and its robots.txt entry. |
| `AGENT_COMMERCE_ENABLED`, `AGENT_HOSTED_PAYMENT_ENABLED`, `PRODUCT_FEEDS_ENABLED` | agent surface | folded into `TenantConfig` as `agentCommerceEnabled` and friends, enforced by the gateway; `chat_widget` builds on the first |
| `BLOG_COMMENTS_MODERATION_ENABLED` | (s) | off by default. Whether a new comment waits for the store's approval ("Blog comment moderation" below); clients read each comment's `approved` |
| `CHECKOUT_OFFER_ENABLED` | (s) | off by default; whether the checkout quote offers one more product at a buy-X-get-Y price. A client reads the quote's `checkoutOffer`, null while off (`docs/order/creation.md` §3.0). Without effect while `promotions` is off |
| `INDEXNOW_ENABLED` | (s) | the batched IndexNow notification (`docs/indexnow.md`); only its key is read by the storefront, from `TenantConfig.indexnowKey`, empty while off |
| `ACS_SINGLE_DOWNLOAD_MARKS_PRINTED` | (s) | on by default: a staff download of one ACS voucher marks it printed; off, only the bulk label printing does. A customer's download never does (`docs/order/shipping-acs.md`) |
| `META_CAPI_ENABLED`, `GA4_MEASUREMENT_PROTOCOL_ENABLED`, `GOOGLE_ADS_SERVER_PURCHASES_ENABLED`, `MYDATA_ENABLED`, `ACS_DYNAMIC_PRICING_ENABLED`, `B2B_LOYALTY_ENABLED`, `LOYALTY_NEW_CUSTOMER_BONUS_ENABLED`, `LOYALTY_TIER_MULTIPLIER_ENABLED` | (s) | never read by a client |
| `UNREFERENCED_FILES_DELETE_ENABLED` | (s) | off by default; whether the weekly sweep deletes the uploads nothing uses or only counts them (`docs/unreferenced-files.md`) |
| `CHAT_BRAND_GUIDE_ENABLED` | (s) | off by default; whether the shoppers' chat reads the store's brand guide via `GET /api/v1/agent/internal/brand-guide` (`docs/builder/brand-guide.md`) |

The setting names and defaults are `EXTRA_SETTINGS_DEFAULTS` (`src/settings/store_settings.py`);
a new `*_ENABLED` setting gets its row here when it is added.

`ACCOUNT_LOGIN_BY_CODE_ENABLED`, `MFA_*_ENABLED`, `DB_POOL_ENABLED` and the
other constants of `src/settings/` are deployment configuration, not store
settings.

## Features, gates and dependencies

| Feature | Plan flag | Settings (all on) | Gated in |
|---|---|---|---|
| `web_push` | | `CUSTOMER_ACCOUNTS_ENABLED`, `WEB_PUSH_ENABLED` | Device registration, listing and delivery. A customer can still unsubscribe with push off. |
| `customer_accounts` | | `CUSTOMER_ACCOUNTS_ENABLED` | the identity routes by `src/tenant/middleware.py` (`CustomerAccountsMiddleware`), `src/agent/views.py` (`AgentAPIView`), a sign-in already held by the authenticators ("Customer accounts" below); the account mail (`src/user/emails.py`), and an account's abandoned-checkout reminder (`src/cart/checkout_reminder.py`) |
| `blog` | `blog_enabled` | | `src/blog/views/` (posts, categories, authors, tags) |
| `blog_comments` | `blog_enabled` | `CUSTOMER_ACCOUNTS_ENABLED`, `BLOG_COMMENTS_ENABLED` | `src/blog/views/comment.py`, `src/blog/views/post.py` |
| `product_reviews` | | `CUSTOMER_ACCOUNTS_ENABLED`, `PRODUCT_REVIEWS_ENABLED` | `src/product/views/review.py`, `src/product/views/product.py` |
| `account_reviews` | | `CUSTOMER_ACCOUNTS_ENABLED`, `PRODUCT_REVIEWS_ENABLED`, `ACCOUNT_REVIEWS_ENABLED` | `src/user/views/account.py` |
| `favourites` | | `CUSTOMER_ACCOUNTS_ENABLED`, `CATALOGUE_ENABLED`, `FAVOURITES_ENABLED` | `src/product/views/favourite.py`, `src/user/views/account.py` (`favourite_products`), `src/agent/views.py`; the favourites notifications (`src/product/tasks.py`) |
| `newsletter` | | `NEWSLETTER_ENABLED` | `src/user/views/` subscription views (token links in sent emails stay open) |
| `feedback` | | `FEEDBACK_ENABLED` | `src/contact/views.py` |
| `loyalty` | `loyalty_enabled` | `CUSTOMER_ACCOUNTS_ENABLED`, `LOYALTY_ENABLED` | `src/loyalty/views/loyalty.py`, `src/agent/views.py`; earning, redeeming and the pause through `LoyaltyService.is_enabled` |
| `promotions` | `promotions_enabled` | `PROMOTIONS_ENABLED` | `src/promotion/views.py`, cart coupon actions |
| `gift_cards` | `gift_cards_enabled` | `CATALOGUE_ENABLED`, `GIFT_CARDS_ENABLED` | `src/giftcard/views.py` (a purchase's status stays open) |
| `wholesale` | `b2b_enabled` | `CUSTOMER_ACCOUNTS_ENABLED`, `B2B_WHOLESALE_ENABLED` | `src/b2b/views.py`; pricing through `B2BService.is_enabled` |
| `b2b_invoicing` | | `B2B_INVOICING_ENABLED` | `src/order/checkout/billing.py` (`billing_fields`: `document_type=INVOICE` is a 400, through `feature_on`) |
| `product_suggestions` | `recommendations_enabled` | `CATALOGUE_ENABLED`, `PRODUCT_SUGGESTIONS_ENABLED` | `src/recommendation/views.py`, `src/search/views/`; the order email, candidate rebuilds and weight learning through `recommendation.context.recommendations_active` |
| `product_alerts` | | `CATALOGUE_ENABLED`, `PRODUCT_ALERTS_ENABLED` | `src/product/views/alert.py` |
| `price_history` | | `PRICE_HISTORY_ENABLED` | `src/product/views/product.py` (`price_history`, `GET /product/{id}/price-history`) |
| `contact_attachments` | | `CONTACT_ATTACHMENTS_ENABLED` | `src/contact/views.py` (`contact-attachment`) |
| `chat_widget` | `agent_commerce_enabled` | `AGENT_COMMERCE_ENABLED`, `CHAT_WIDGET_ENABLED` | `/api/v1/agent/*` by the agent-commerce gates; the gateway's own `/chat` is enforced there |
| `catalogue` | | `CATALOGUE_ENABLED` | `src/product/views/` (products and their public actions, categories, category images, product images, brands, attributes, attribute values), `src/search/views/` (`product_meili_search` in `product.py`, and `search_trending` in `trending.py` for the product queries) |
| `staff_ai_access` | | `STAFF_AI_ACCESS_ENABLED` | `src/agent/staff_views.py` (all of `/api/v1/agent/staff/*`, a connected app's token included), and the staff consent on the connect host (`src/agent/staff_connect.py`); the gateway refuses `/mcp/admin` on the same answer |
| `cart` | | `CATALOGUE_ENABLED`, `CART_ENABLED` | `src/cart/views/` (every cart and cart-item action but the staff `cart/list`), `src/order/views/order/viewset.py` (`get_permissions`; listing, reading and paying existing orders stay open) |

`chat_widget` is the one feature whose consumer endpoint is not Django's:
the widget talks to the agent gateway, which refuses a store whose agent
commerce is off. Django states the widget's own switch in `features`; the
gateway does not read `CHAT_WIDGET_ENABLED`, so a store that hides the
widget still has a live `/chat` (flipping it back needs no deploy).

## Customer accounts

`CUSTOMER_ACCOUNTS_ENABLED` (default on) lets a store run without customer
accounts: a store that sells to guests only, or sells nothing. It is a store setting the store's own admin edits, not a plan flag; a sign-in a shopper already holds is left to expire, never revoked; the customers' data is kept; reviews and comments need accounts. Off, on that store's hosts:

- **The identity routes answer 404.** Every view `src/urls/__init__.py` mounts
  in its three customer identity groups (`CUSTOMER_IDENTITY_VIEWS`):
  allauth's headless API (`/_allauth/**`: config, session, sign-in,
  sign-up, login by code, password reset, email verification, the
  provider redirect and token, MFA, WebAuthn and passkeys, sessions, token
  refresh) and the TOTP image; allauth's pages and the social providers'
  callbacks (`/accounts/**`, with or without a language prefix); and the
  store's OIDC provider (`/.well-known/openid-configuration`,
  `/.well-known/jwks.json`, `/.well-known/oauth-authorization-server`,
  `/identity/o/**`). `tenant.middleware.CustomerAccountsMiddleware` refuses
  them on the resolved view with the `feature_gate:refused` log line, so a
  route an allauth upgrade adds inside those groups is refused with them,
  and `tests/integration/tenant/test_customer_accounts.py` fails for an
  identity route mounted outside them. allauth's own hooks would not do:
  `is_open_for_signup` closes sign-up only. The agent routes acting for a
  linked shopper (`/api/v1/agent/me`, `/me/orders`, `/me/loyalty`,
  `/me/favourites`) refuse through `AgentAPIView`; the gateway's internal
  reads (`/api/v1/agent/internal/*`) and the store team's
  `/api/v1/agent/staff/*` are not a shopper's and stay.
- **A sign-in a shopper already holds is none.** Every authenticator that
  can return a customer answers as if no credential had been sent: the
  Knox token (`BoundedTokenAuthentication`, before the lookup, so it is not
  renewed either), the session (`StoreSessionAuthentication`), the OIDC
  access token (`AgentTokenAuthentication`), the cart agent token
  (`is_auth_token_live`) and a WebSocket ticket. An account endpoint
  refuses the request as it refuses a guest's (401, or the 404 of a
  feature gate that answers first), and no WebSocket ticket can be minted.
  A page a guest may use serves it as a guest's: a stale token riding
  along a checkout makes a guest order, not an error.
- **What needs an account is off.** `web_push`, `favourites`, `product_reviews` (with
  the star average and count, below), `account_reviews`, `blog_comments`,
  `loyalty` (a `LoyaltyPause` opens, as it does for `LOYALTY_ENABLED`) and
  `wholesale` list the switch in their rows. The account mail (allauth's,
  the data export, re-engagement) is skipped as "Off: Customer accounts
  feature". The abandoned-checkout reminder goes to no account; a guest who
  ticked the checkout's box still gets it. No in-app notification is
  written for a shopper (`notification.services.create_user_notification`,
  the one writer the order, carrier, loyalty, favourites and blog tasks
  share, returns `None`): no sign-in that could read it is accepted, and a
  kept one would greet the shopper as a backlog once accounts are back.
  The newsletter's "already subscribed" mail to an account's address
  leaves out its link to `/account/subscriptions/`, as a guest's does.
- **Every order is served as a guest's.** An account holder cannot sign in
  to reach their orders, so the order's uuid opens it as it opens a guest's
  (`Order.served_as_guest`, for `GUEST_ORDER_ACCESS_DAYS`): the order API's
  uuid routes, the lookup by number and email, and the receipt download. The emails and documents that link
  to an order (`src/order/storefront_links.py`: ACS out for delivery, BOX NOW at the locker, the receipt's QR before
  AADE's) send such an order, and a guest's on any store, to the order
  confirmation by uuid, `/checkout/success/{uuid}`, and only an account
  holder's order on a store with accounts to `/account/orders/{id}`. In-app
  notifications, read only signed in (so written only where accounts are
  on), keep the account page.

What stays: guest checkout and guest orders by UUID, the newsletter form,
product alerts, the contact and feedback forms, gift-card purchase and
promotions, all anonymous already. The store team signs in at the store's
`/admin/` (`PlatformStaffBackend`, never allauth), and a `StaffBearer`
token or a staff session is a platform identity, never a customer: both
keep working, which support and GDPR requests need. Customers, their
orders and addresses are kept; switching accounts back on restores every
dependent feature as the store left it, and shoppers sign in again. The
platform host is not a store: it does not mount `/accounts/` or
`/_allauth/` at all (their social, session and authenticator tables exist in
store schemas only), so the switch never reaches it.

A client reads `features.customerAccounts`. The storefront stops asking
for anything account-related and clears a stale session, and the agent
gateway stops offering its `my_*` tools and serves a stale bearer
anonymously; both ship before a store switches its accounts off, because a
gated route a live client still calls is not something the contract check
can catch.

## Reviews and the star average

A store whose reviews are hidden (by their own switch, or with no
customer accounts) also hides the star average and the review count. While `product_reviews` is off, the product serializers
(`ProductSerializer` and its detail tiers) serve `reviewAverage: 0.0` and
`reviewCount: 0`, and the product page's `ratingDistribution` all zeros, what a product without reviews serves, and the search hit
serializer serves `reviewCount: 0` and `reviewAverage: null`. The fields
keep their shape: making a field nullable is a loosening that the live
storefront's schemas reject.

## Daily reading

A store with both `blog` and `loyalty` can set `LOYALTY_STREAK_POINTS` above
zero to pay a small bonus. The default is zero. The browser reports the read,
so a script can report one too. Publish the rules in the store's loyalty terms
before switching this on. The platform privacy policy includes the
`reading-streak` marker beside the quiz section. Stores with their own
policy must add the marker before enabling rewards.

The section appears while the store rewards daily reading or still keeps
any reading record. It states the platform's
`LOYALTY_STREAK_RETENTION_DAYS` (default 90; the platform refuses to start
with 38 or less). Every day, in suspended stores too and with rewards off,
the sweep deletes a record that many days after its last read or last change
of the badge, whichever is later, with its longest run and badge choice. A
returning reader starts with the badge off. Account deletion removes the
record too.

`POST /api/v1/loyalty/streak/read` takes no body. A signed-in customer with a
verified email can count one read per local calendar day (`TIME_ZONE`, as for
quizzes). The first read after a gap spends one day of grace for each missed
day. A gap beyond the remaining allowance starts a new run. Only reading days
count towards `LOYALTY_STREAK_DAYS` (7). The allowance
`LOYALTY_STREAK_GRACE_DAYS` (1) renews with each run. Lowering the target
applies on the next qualifying read. Raising it leaves a completed run paid.
The completion day still shows the result. The following day starts fresh.

`LOYALTY_STREAK_DAYS` accepts 1 to 31 (`LOYALTY_STREAK_MAX_DAYS`, validated
by `loyalty.setting_validators.validate_streak_days`) and
`LOYALTY_STREAK_GRACE_DAYS` accepts 0 to 7 (`LOYALTY_STREAK_MAX_GRACE_DAYS`,
validated by `loyalty.setting_validators.validate_streak_grace`), so no run
can outlast `LOYALTY_STREAK_RETENTION_DAYS`.

The account lock serializes updates. The bonus and the run commit together.
The ledger UUID is unique for the account and completion date. Like quiz
rewards, the bonus earns no XP and never expires. The customer's loyalty
summary includes `streak`, null while off; its `badge` is the badge's name in
the request language, null while the store has none (nothing to switch on). The agent's summary stays unchanged.

`PUT /api/v1/loyalty/streak/badge` sets `showBadge` for the caller alone.
Switching the badge on requires a verified email; switching it off is always
allowed so consent can be withdrawn even if the address is no longer verified.
Switching it off before the first read deletes the record. While the store
does not reward reading the route answers 404 and comments carry no badge:
a change of a setting the badge hangs on, or of the loyalty switch, purges
the blog.
The badge route has its own per-account request limit (`ReadingBadgeThrottle`),
separate from `ReadingThrottle`. The badge defaults to off. With consent,
comments show the badge while the run could still continue: the gap since the
last read is at most one day plus the grace days left in that run
(`LOYALTY_STREAK_GRACE_DAYS` minus grace days used). This holds even when that
read completed a run. Comments return `readingBadge` in the request language
(`LOYALTY_STREAK_BADGE_EL` or `LOYALTY_STREAK_BADGE_EN`). A blank name hides
the badge. A preference change or deletion of a record with
the badge on queues a batched purge of the blog, which runs
`PURGE_DELAY_SECONDS` after the commit (`core.cache.invalidation`). A run can end without
a write at a local day boundary. In that case a cached comment can still
show the badge until its entry in the blog cache expires.

## Blog comment moderation

`BLOG_COMMENTS_MODERATION_ENABLED` (off by default) is read by
`BlogCommentWriteSerializer.save` (`src/blog/serializers/comment.py`), the one
write path for a shopper.

- Off, a new comment or reply is stored `approved` and shows at once. An edit
  never changes `approved`.
- On, a new comment or reply is stored waiting, whoever writes it. An owner's
  change to the text, post or parent of an approved comment sends it back to
  waiting; an update that changes nothing, and a staff edit, leave it alone.
- Turning it on changes no published comment, and turning it off publishes
  none that waits: staff approve those in the admin.
- Each comment that starts waiting emails the store's staff
  (`ops.comment_pending`, `docs/emails/types.md`).

A waiting comment is served to store staff only, and to its author in their own
lists (`GET /blog/comment/my_comments`, `GET /user/account/{id}/blog_post_comments`),
at its own address (`GET`, `PATCH` and `DELETE /blog/comment/{id}`, so they can
read, edit or delete it; not delete it while it waits and others have replied
to it, `403 comment_has_replies`, since a delete takes the replies with it) and
their data export. Every other read and count
leaves it out, a reply's `parentComment` included (`null`). The create and
update answers carry `approved`, which tells a client which message to show.

## Cart and catalogue

The agent gateway calls the cart and catalogue routes (`/cart`, `/cart/item`,
`/cart/reserve-stock`, `/order`, `/product`, `/product/category/all`), so both
are features in `STORE_FEATURES`, not presentation preferences: their
shopper-facing actions refuse (404, `feature_gate:refused`; the lists below)
and the gateway stops offering the cart,
checkout and catalogue tools, the feeds and the chat's product tools. A
client reads a field missing from `features` as off, so a new feature ships
Django first (an addition), then its clients.

What refuses when `catalogue` is off: the public product routes, their
actions, categories, category images, product images, brands, attributes,
attribute values, `search/product` and the product `search/trending`, plus
what only exists with a catalogue (favourites, gift cards, product alerts,
suggestions, each listing `IsCatalogueEnabled` in its entry). What
refuses when `cart` is off: the cart and cart-item actions and order
create. A store without a catalogue has no cart either.

Who stays served. The gate is on the shopper-facing action, and the store's
own staff routes carry none: the staff cart listing (`cart/list`) and the
create, update and delete of the catalogue records (all
`StoreStaffModelPermissions`) answer whatever the switch says, so a store
can prepare a catalogue before it publishes one. A route that shoppers and
staff share (a product list, a cart-item list) refuses for everyone, the way
the blog gates do. Orders a store already has stay readable and payable
(list, detail, the payment and cancel actions, `viva_return`) with the cart
off; `GET /order` is the customer's history either way.

## Store languages

`Tenant.available_locales` is the list of languages a store's storefront
serves; empty means the default locale only. Platform staff set it on the
tenant form's "Identity and contact" tab (`TenantAdmin.fieldsets`); a store
operator does not see it, because it is not in `TENANT_SELF_EDITABLE_FIELDS`.
The field accepts only `STOREFRONT_LOCALES` (the storefront's routes, kept apart from
`settings.LANGUAGES`, which names the content languages) and
must contain `default_locale`. Adding a language also needs that language's
legal documents to exist (`tenant.models.tenant_rules.validate_legal_documents_for_new_locales`).

A change purges what the storefront cached for the store: the language
switcher and hreflang set of every page, and the sitemap
(`purge_store_locales_task`: the `store_pages` and `sitemap_seo` surfaces).
It is queued once the change commits and held for
`STOREFRONT_TENANT_CACHE_SECONDS`, because the storefront reads the list from
its copy of the tenant-resolve payload and a purge before that copy expires
would re-cache pages rendered from the old list. A save that leaves the list
unchanged queues nothing.

`purge_store_locales_task` and `purge_store_pages_task` (the purge a feature
switch queues) are retried, with backoff, while a retry can fix the failure (no
answer, a 408, 429 or 5xx, a lost database). What no retry can fix (another
4xx, a store with no primary domain) fails the task at once, logged once at
ERROR.

## The admin

The store admin shows a feature by one rule: **a feature's surface is shown
when the store can use the feature, or when it holds records.** Nothing that
exists is made unreachable, nothing empty and unusable is shown, and a hidden
page is refused (403), not only unlinked. `src/admin/features.py` is the one
registry: `FEATURES` is `STORE_FEATURES` plus `retail_documents`
(`MYDATA_ENABLED`, a server-side setting no client reads), and
`FEATURE_SURFACES` names the model pages each feature owns.

A feature is in one of three states (`Availability`): `LIVE`, `SETTING_OFF`
(plan on, the store's setting off) or `UNAVAILABLE` (off the plan). It is
read once per request (`store_features(request)`; the settings in one
`store_settings` read), through the same plan flag and settings as the API.

| Surface | Shown | Off |
|---|---|---|
| **Setup** page (tiers, promotions, slots, products and catalogue pages), a product's loyalty-points and alert fields | the plan allows it; with the setting off only to a role that can switch it on (`extra_settings.change_setting`: OWNER, ADMIN) | "Off" badge; STAFF do not see it; off the plan, hidden |
| **Record** page (receipts, ledgers, subscriptions, orders, carts) | live, or the table has rows | "Off" badge; off the plan the rows are read-only (no add, change or delete); with only the setting off nothing new is added |
| **Per-object** surface: inline, fieldset, field, list filter | live, or this object (a filter: any row) has data for it | the order of an invoice keeps its Billing / Invoice fields, an order that was charged a loyalty discount keeps the field |
| **Action** that creates a record | the feature is live | refused |

In the menu (`admin.navigation.store_sidebar`) an entry that is off folds away
in the last group, "Rarely used or off", with the pages opened a few times a year
(`rare=True`). Orders, products, reviews
and customers come first, under the dashboard. A page where work can wait (one
the dashboard's "Needs attention" list or an alert opens) is never marked rare,
whatever waits there now.

The store settings (`src/admin/store_settings.py`) are one list by subject, with
each value in words, and one box on a setting's own page. Nobody adds or deletes
one: a setting the code does not declare is read by nothing. Those of the
`platform` subject (the demo accounts, a few technical limits) are left out of
the list, the search and the change page for a store's own team, as the store
profile (`TenantAdmin`) leaves out every field that is not in
`TENANT_SELF_EDITABLE_FIELDS`, but for its plan and the `display_*` rows made for
it (its term, its languages, whether its sender address and Google Ads link are
in use). An alert names a setting as the list does, from `SETTING_TEXTS`, and
never one its reader cannot open. The list and the ⌘K palette search through the
same function, `setting_texts.matching_names`: names, texts, subjects and code
names, in every admin language at once, without case or accents, and Greek typed
in Latin letters (`search.transliteration`).

How it is wired:

- `BaseModelAdmin` (via `FeatureGatedModelAdmin`) answers
  `has_module_permission` and the four object permissions from the model's
  placement, so the sidebar, the dashboard links and the ⌘K palette (all built
  from `has_module_permission`) and a typed URL follow the same predicate.
  `MyAdminSite.get_tabs_list` keeps a tab of `UNFOLD["TABS"]` only while its
  page opens, through Unfold's own per-tab `has_permission`.
- An admin action follows the same predicate only because its decorator names
  the permission (`permissions=["change"]`): Unfold serves `actions_list`,
  `actions_row` and `actions_detail` at URLs of their own and checks nothing
  but what the decorator was given. An action with none ran for every
  signed-in member of the store's staff, on a read-only page too;
  `tests/unit/admin/test_actions_declare_permissions.py` fails for one.
- `feature_gates` on an admin lists `Gate(feature, fields=…, filters=…,
  kind=…, data=Q(...))`: the fields (an emptied fieldset goes with them) and the
  list filters hidden while the feature is not shown. `data` is the filter that
  says what "this object has data" means; without it, any row of the feature's
  own pages.
- `FeatureInline` (`feature = "…"`) gates an inline: Django already drops an
  inline with no permission, so its tab goes without touching `get_inlines`.
- A new feature-owned page is added to `FEATURE_SURFACES`; a new gated inline
  names its feature. `tests/integration/admin/test_feature_gating.py` walks
  the registry and fails for a placed model whose admin is not gated, a gate
  naming a field or filter the admin does not declare, and an inline of a
  feature's records that is not a `FeatureInline`.
- Two predicates for receipts, kept apart on purpose: `retail_documents` is
  `MYDATA_ENABLED`, when the pages are *shown* (an owner who switched myDATA on
  but is not ready still sees where receipts will appear); `MyDataConfig.is_ready`
  (environment, FHM ground, credentials) is when the platform can *issue*, and
  the order's "Invoicing & myDATA" actions ask it (`has_issuing_permission`).
