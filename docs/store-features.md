# Store features

What a store can switch on or off, how a client learns the answer, and how the store admin shows it.
Read this before you add or change a `*_ENABLED` switch, a 404 gate, or anything a switch hides.
How settings are stored, validated and served is in [store settings](store-settings.md).

| File | What it does |
|---|---|
| `src/tenant/features.py` | `STORE_FEATURES`, `STORE_PREFERENCES`, `feature_on`, `effective_features` |
| `src/tenant/permissions.py` | the gates and the refusal log |
| `src/tenant/serializers.py` | `StoreFeaturesSerializer` |
| `src/tenant/customer_accounts.py`, `src/tenant/middleware.py` | customer accounts switched off |
| `src/admin/features.py`, `src/admin/mixins.py`, `src/admin/navigation.py` | what the admin shows |

## When a feature is on

A feature is **on** when its plan flag on `Tenant` (if it has one) and every store setting it needs are
on. `STORE_FEATURES` names the same permission classes that answer 404, so `TenantConfig.features` can
never disagree with the API.

- **A client reads `features` and nothing else.** It never combines a plan flag with a setting, copies a
  default, or keeps a fallback for a setting it could not fetch.
- **Off is a bare 404**, the same as a route that does not exist. The exception is `b2b_invoicing`: an
  invoice order is refused with a 400.
- **The platform host is not a store.** Every feature reads `false` there, and the gates never refuse.
- **Dependencies are in the table row.** `account_reviews` lists the customer accounts and product
  reviews gates beside its own switch.
- **Views use `feature_gates(name)` and services use `feature_on(name)`**, never the classes directly, so
  a dependency added to a row applies everywhere.

## Adding a feature

1. Write a permission class.
2. Add a `STORE_FEATURES` row.
3. Add the field to `StoreFeaturesSerializer` and to the builder's `StoreFeatureStatesSerializer`.
4. Regenerate `schema.yml`.
5. Add a row to `SERVED_BY` in `tests/integration/tenant/test_store_features.py`.
6. Add the setting to the table below.
7. Ship Django first: a client reads a field missing from `features` as off.

Removing or loosening a field of `features` takes two releases, storefront first.

## Every `*_ENABLED` setting

| Class | Meaning |
|---|---|
| (a) store feature | the store offers it, and the API refuses when it is off. It is in `STORE_FEATURES` |
| (b) presentation preference | a look-and-feel choice with no API behind it. Served in `TenantConfig.preferences` (`STORE_PREFERENCES`), so a client reads it from the tenant payload |
| (s) server-side switch | read by tasks and integrations, never by a client |

A change to a feature or preference switch purges the store's pages and the storefront's copy of the
tenant payload.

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

The names and defaults are `EXTRA_SETTINGS_DEFAULTS` (`src/settings/store_settings.py`). Every new
`*_ENABLED` setting gets a row here. Constants such as `ACCOUNT_LOGIN_BY_CODE_ENABLED`,
`MFA_*_ENABLED` and `DB_POOL_ENABLED` are deployment configuration, not store settings.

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

`chat_widget` is the one feature whose endpoint is not Django's. The widget talks to the agent gateway,
which refuses a store whose agent commerce is off but does not read `CHAT_WIDGET_ENABLED`. A store that
hides the widget still has a live `/chat`.

## Refusal log

Each refusal logs `feature_gate:refused` (`tenant.permissions.log_refusal`). The
`GrooveShopFeatureGateRefused` alert in `grooveshop-infrastructure` reads it.

| Field | Meaning |
|---|---|
| `gate`, `switch`, `route`, `method` | what was refused |
| `caller` | `gateway` or `storefront` when the request carries that client's secret, else `unverified` |
| `edge` | `true` when it carried the proof that it came through our Cloudflare |
| `client_hash` | a keyed hash of the address (IPv6 by its /64), to count clients. Never the address |

- `storefront` means the call came through our server, not that one of our pages made it. A script
  calling a route the server forwards reads the same.
- `edge: false` means no proof reached Django, not that the call came from inside the cluster. A route
  cached without `varies` drops the visitor's headers, and another Cloudflare zone carries no proof.
- Staging has no `ORIGIN_VERIFY_SECRET`, so `edge` is always `false` there. Without the proof the hash
  is of the peer, so one visitor can have two hashes.

## Cart and catalogue off

Both are features, not preferences, because the agent gateway calls these routes and stops offering the
cart, checkout, catalogue tools, feeds and the chat's product tools when they are off.

| Switch off | What refuses |
|---|---|
| `catalogue` | public product routes and their actions, categories, images, brands, attributes and values, `search/product`, product `search/trending`, and what needs a catalogue: favourites, gift cards, product alerts, suggestions, and the cart |
| `cart` | cart and cart-item actions, and order create |

- **Staff routes stay.** The staff cart listing and creating, editing and deleting catalogue records
  (`StoreStaffModelPermissions`) work with the switch off, so a store can prepare before it publishes.
- A route shoppers and staff share, such as a product list, refuses for everyone.
- **Existing orders stay readable and payable** with the cart off: list, detail, payment, cancel and
  `viva_return`.

## Customer accounts

`CUSTOMER_ACCOUNTS_ENABLED` (on by default) lets a store run without accounts: one that sells to guests
only, or sells nothing. The store edits it in its own admin. It is not a plan flag. Customers, their
orders and addresses are kept, and a sign-in a shopper already holds is left to expire, never revoked.

When it is off, on that store's hosts:

### The identity routes answer 404

These are the views `src/urls/__init__.py` mounts in its customer identity groups
(`CUSTOMER_IDENTITY_VIEWS`):

- allauth's headless API (`/_allauth/**`: config, session, sign-in, sign-up, codes, password reset,
  email verification, providers, MFA, passkeys, sessions, token refresh) and the TOTP image;
- allauth's pages and social callbacks (`/accounts/**`, with or without a language prefix);
- the store's OIDC provider (`/.well-known/openid-configuration`, `/.well-known/jwks.json`,
  `/.well-known/oauth-authorization-server`, `/identity/o/**`).

`CustomerAccountsMiddleware` refuses them by resolved view, so a route an allauth upgrade adds to these
groups is refused too. allauth's own `is_open_for_signup` would close sign-up only.
`tests/integration/tenant/test_customer_accounts.py` fails for an identity route mounted outside the
groups.

The agent routes that act for a linked shopper (`/api/v1/agent/me`, `/me/orders`, `/me/loyalty`,
`/me/favourites`) refuse through `AgentAPIView`. The gateway's internal reads
(`/api/v1/agent/internal/*`) and the store team's `/api/v1/agent/staff/*` are not a shopper's, and stay.

### A sign-in the shopper holds counts for nothing

Every authenticator that can return a customer answers as if no credential had been sent: the Knox
token, the session, the OIDC access token, the cart agent token and a WebSocket ticket. The Knox token
is not renewed either.

- An account endpoint refuses like a guest's (401, or the 404 of a gate that answers first).
- A page a guest may use serves the request as a guest's, so a stale token at checkout makes a guest
  order, not an error.
- No WebSocket ticket can be minted.

### What needs an account is off

- `web_push`, `favourites`, `product_reviews`, `account_reviews`, `blog_comments`, `loyalty` and
  `wholesale` list the switch in their rows. A `LoyaltyPause` opens, as when loyalty is switched off.
- Account mail (allauth's, the data export, re-engagement) is skipped as "Off: Customer accounts
  feature".
- No in-app notification is written for a shopper (`create_user_notification` returns `None`), so none
  pile up for when accounts come back.
- The abandoned-checkout reminder goes to no account. A guest who ticked the box still gets it.
- The newsletter's "already subscribed" mail to an account's address leaves out the link to the account
  page.

### Every order is a guest's order

Nobody can sign in, so the order's uuid opens it (`Order.served_as_guest`, for
`GUEST_ORDER_ACCESS_DAYS`): the uuid routes, the lookup by number and email, and the receipt download.

Links in emails and documents (`src/order/storefront_links.py`) go to `/checkout/success/{uuid}`, as for
any guest. Only an account holder's order on a store with accounts links to `/account/orders/{id}`.

### What stays

Guest checkout and orders by uuid, the newsletter form, product alerts, the contact and feedback forms,
gift card purchase and promotions. The store team still signs in at `/admin/`
(`PlatformStaffBackend`), and `StaffBearer` tokens and staff sessions keep working, which support and
GDPR requests need. The platform host has no `/accounts/` or `/_allauth/` at all.

In-app notifications keep linking to the account page: they are read only by someone signed in.

A client reads `features.customerAccounts`. The storefront then stops asking for anything
account-related and clears a stale session. The gateway stops offering its `my_*` tools and serves a
stale bearer anonymously. Both must be deployed before a store switches accounts off, because the API
contract check cannot catch a live client that still calls a gated route.

## Reviews and the star average

While `product_reviews` is off (its own switch, or no customer accounts), products also hide their
rating. `ProductSerializer` and its detail tiers serve `reviewAverage: 0.0`, `reviewCount: 0` and a
`ratingDistribution` of zeros. The search hit serves `reviewCount: 0` and `reviewAverage: null`. The
fields keep their shape, because making one nullable breaks the live storefront.

## Store languages

`Tenant.available_locales` lists the languages a store's storefront serves. Empty means the default
locale only.

- Platform staff set it on the store form's "Identity and contact" tab. A store operator does not see it.
- It accepts only `STOREFRONT_LOCALES`, which is separate from the content languages in
  `settings.LANGUAGES`, and must contain `default_locale`.
- Adding a language needs that language's legal documents to exist
  (`validate_legal_documents_for_new_locales`).

A change purges the storefront's pages and sitemap for the store (`purge_store_locales_task`: the
`store_pages` and `sitemap_seo` surfaces). It runs
`STOREFRONT_TENANT_CACHE_SECONDS` after the commit, so the storefront's old copy of the language list
has expired first. A save that leaves the list unchanged queues nothing.

`purge_store_locales_task` and `purge_store_pages_task` (a switch change) retry with backoff while a
retry can help: no answer, 408, 429, 5xx or a lost database. Any other 4xx, or a store with no primary
domain, fails at once with one `ERROR`.

## Blog comment moderation

`BLOG_COMMENTS_MODERATION_ENABLED` (off by default) is read by `BlogCommentWriteSerializer.save`, the
one write path for a shopper.

| Moderation | New comment or reply | Owner changes an approved one | Other update |
|---|---|---|---|
| off | approved, shown at once | stays approved | unchanged |
| on | waits, whoever writes it | waits again (text, post or parent) | unchanged, staff edits included |

Turning it on changes no published comment. Turning it off publishes none that waits: staff approve those
in the admin. Each comment that starts waiting emails the store's staff (`ops.comment_pending`,
[email types](emails/types.md)).

A waiting comment is visible to:

- store staff;
- its author, in `GET /blog/comment/my_comments`, `GET /user/account/{id}/blog_post_comments`, their data
  export, and `GET`, `PATCH`, `DELETE /blog/comment/{id}`.

The author cannot delete it while others have replied (`403 comment_has_replies`), because a delete takes
the replies with it. Every other read and count leaves it out, `parentComment` of a reply included
(`null`). The create and update answers carry `approved`, which tells a client what to say.

## Daily reading

A store with `blog` and `loyalty` can set `LOYALTY_STREAK_POINTS` above zero (default 0) to pay a small
bonus for reading on consecutive days. The browser reports the read, so a script can report one too.

**Before switching it on**, publish the rules in the store's loyalty terms. The platform privacy policy
has the `reading-streak` marker. A store with its own policy must add it.

### Counting

- `POST /api/v1/loyalty/streak/read` takes no body. A signed-in customer with a verified email counts one
  read per local calendar day (`TIME_ZONE`).
- The first read after a gap spends one day of grace per missed day. A gap beyond the remaining grace
  starts a new run.
- Only reading days count towards `LOYALTY_STREAK_DAYS` (default 7). The allowance
  `LOYALTY_STREAK_GRACE_DAYS` (default 1) renews with each run.
- Lowering the target applies at the next qualifying read. Raising it leaves a completed run paid.
- The completion day still shows the result. The next day starts fresh.
- `LOYALTY_STREAK_DAYS` accepts 1 to 31 and `LOYALTY_STREAK_GRACE_DAYS` 0 to 7, so no run can outlast
  `LOYALTY_STREAK_RETENTION_DAYS`.

The bonus and the run commit together under a lock on the account, and the ledger's unique UUID (account
and date) stops a second payment. The bonus never expires and earns no XP. The loyalty summary has
`streak` (`null` while off). The agent's summary does not.

### The badge on comments

- `PUT /api/v1/loyalty/streak/badge` sets `showBadge` for the caller. The default is off.
- Switching it on needs a verified email. Switching it off is always allowed, so consent can be withdrawn.
  Switching it off before the first read deletes the record.
- While the store does not reward reading, the route answers 404 and comments carry no badge. It has its
  own rate limit (`ReadingBadgeThrottle`).
- A consenting reader's comments show the badge while their run could still continue: the gap since the
  last read is at most one day plus the grace days left, even if that read completed a run.
- Comments return `readingBadge` in the request language (`LOYALTY_STREAK_BADGE_EL` or `_EN`). A blank
  name hides it.
- Changing the choice, deleting a record with the badge on, or changing a setting the badge depends on
  purges the blog. A run that ends at midnight writes nothing, so a cached comment can show the badge
  until its blog cache entry expires.

### Retention

`LOYALTY_STREAK_RETENTION_DAYS` (default 90) is set by the platform, which refuses to start at 38 or
less. Every day, in every store, suspended ones too, and with rewards off, the sweep deletes a record
that many days after its last read or badge change, whichever is later. Its longest run and badge choice
go with it. Account deletion removes the record too. The privacy policy section stays while the store
rewards reading or still holds a record.

## What the admin shows

One rule: **a feature's surface is shown when the store can use the feature, or when it holds records.**
Nothing that exists becomes unreachable, nothing empty and unusable is shown, and a hidden page is refused
(403), not only unlinked.

`src/admin/features.py` is the registry. `FEATURES` is `STORE_FEATURES` plus `retail_documents`
(`MYDATA_ENABLED`, a server-side setting), and `FEATURE_SURFACES` names the pages each feature owns. A
feature is `LIVE`, `SETTING_OFF` (on the plan, switched off) or `UNAVAILABLE` (not on the plan), read once
per request.

| Surface | Shown | Off |
|---|---|---|
| **Setup** page (tiers, promotions, slots, products and catalogue pages), a product's loyalty-points and alert fields | the plan allows it; with the setting off only to a role that can switch it on (`extra_settings.change_setting`: OWNER, ADMIN) | "Off" badge; STAFF do not see it; off the plan, hidden |
| **Record** page (receipts, ledgers, subscriptions, orders, carts) | live, or the table has rows | "Off" badge; off the plan the rows are read-only (no add, change or delete); with only the setting off nothing new is added |
| **Per-object** surface: inline, fieldset, field, list filter | live, or this object (a filter: any row) has data for it | the order of an invoice keeps its Billing / Invoice fields, an order that was charged a loyalty discount keeps the field |
| **Action** that creates a record | the feature is live | refused |

In the menu, orders, products, reviews and customers come first, under the dashboard. An entry that is off folds into the last group, "Rarely used or off", with the pages opened
a few times a year (`rare=True`). A page where work can wait, such as one an alert or the dashboard's
"Needs attention" list opens, is never marked rare.

`retail_documents` decides whether the receipt pages are *shown*. Whether the platform can *issue* a
receipt is `MyDataConfig.is_ready` (environment, FHM ground, credentials), which the order's "Invoicing &
myDATA" actions ask (`has_issuing_permission`). So an owner who enabled myDATA but is not ready still sees
where receipts will appear.

### Wiring a new page, inline or action

- `BaseModelAdmin` (`FeatureGatedModelAdmin`) answers the module and object permissions from the model's
  placement, so the sidebar, dashboard, ⌘K palette and a typed URL agree. `get_tabs_list` keeps a tab
  only while its page opens.
- **Every admin action names its permission** (`permissions=["change"]`). Unfold serves actions at their
  own URLs and checks only what the decorator was given. Without one, any staff member of the store could
  run it (`tests/unit/admin/test_actions_declare_permissions.py`).
- `feature_gates` on an admin lists `Gate(feature, fields=…, filters=…, kind=…, data=Q(...))`: the fields
  and list filters hidden while the feature is not shown. `data` says what "this object has data" means.
  Without it, any row of the feature's own pages counts.
- `FeatureInline` (`feature = "…"`) gates an inline.
- Add a new feature-owned page to `FEATURE_SURFACES`. `tests/integration/admin/test_feature_gating.py`
  fails for an ungated admin of a placed model, a gate naming a field or filter the admin does not declare,
  and an inline of a feature's records that is not a `FeatureInline`.
