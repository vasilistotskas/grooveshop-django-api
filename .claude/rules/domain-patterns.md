---
paths:
  - "**/*.py"
  - "src/core/templates/**"
---

# Domain patterns

Find your area, read its document before you change it, and follow the rules listed under it.

## Orders, payments and shipping

- **Orders, payments, carriers, order emails, notifications, myDATA.** Before you change `src/order/`,
  `src/shipping_acs/`, `src/shipping_boxnow/` or `src/pay_way/`, read [`docs/order/index.md`](../../docs/order/index.md)
  (which file to read for which change), that file, and
  [`docs/order/invariants.md`](../../docs/order/invariants.md).
- **Debugging ACS:** read [`docs/acs-debugging.md`](../../docs/acs-debugging.md) first. Every call is logged and
  written to `AcsApiCall`, every pickup-list attempt leaves an `AcsPickupListRun`, and no credential reaches either.
- **Stock:** reserve with `StockReservations` (`reserve_cart_stock()`, `release_reservation()`), which locks with
  `select_for_update()`. `reserve_cart_stock()` replaces the cart's own holds, so a cart never blocks itself. A hold
  lasts `STOCK_RESERVATION_TTL_MINUTES` (store setting) and `StockLog` is the audit trail.

## Sales figures

- **Turnover** ([`docs/turnover-report.md`](../../docs/turnover-report.md), `src/order/reporting/turnover.py`): the one
  definition of net sales, read by `Sales -> Turnover` and the store dashboard. Read it before you add another
  sales figure, so two figures cannot disagree.
- **Profit** ([`docs/profit-report.md`](../../docs/profit-report.md), `src/order/reporting/profit.py`): never an
  estimate; the report, expenses and cost price are the store Owner's alone. Read it before you add a cost or fee
  input.

## Catalogue

- **Prices** ([`docs/product-pricing.md`](../../docs/product-pricing.md), [offered prices](../../docs/offered-prices.md),
  [price per unit](../../docs/price-per-unit.md)): read it before you touch `Product.save`, `final_price`, VAT rates
  or what a promotion does to a listed price. **Never change a price field with `queryset.update()`.**
- **Promotions** ([`docs/promotions.md`](../../docs/promotions.md), `src/promotion/engine/`): read it before you change
  a benefit, condition or `stackable`. No line gets less than its product page shows.
- **Catalogue files and imports** ([`docs/catalogue-files.md`](../../docs/catalogue-files.md),
  [WooCommerce](../../docs/catalogue-woocommerce.md), `src/product/catalogue/`): nothing changes a product before
  Apply, and `changes.save_changes` and `changes.create_product` are the only writers. An import never guesses what a
  file does not say. Pictures are fetched only through `safe_fetch`, and an address's refusal reason is never shown.
  The cost price is in a file only for a holder of `product.manage_cost_price`. A foreign key to `Product` that is a
  part of it, not a use of it, goes in `uses._OWN`, or undoing an import counts it.
- **Recommendations** ([`docs/recommendations-engine.md`](../../docs/recommendations-engine.md)): read it before you
  touch `src/recommendation/`, `src/product/models/relation.py` or the `cart` surface.
- **Review answers** ([`docs/review-answers.md`](../../docs/review-answers.md), `src/product/review_answers.py`): it is
  the only writer of `ReviewAnswer`. Read it before you add another way to write one.
- **Search:** Greeklish is transliterated at index time, and queries reach Meilisearch verbatim. Read
  [`docs/search/greeklish.md`](../../docs/search/greeklish.md) before you touch transliteration, `MeiliMeta` search
  settings or `src/search/views/`, and [`docs/search/facets.md`](../../docs/search/facets.md) before you change how
  `src/search/views/product.py` builds facets.

## Store settings and features

- **Store settings:** read every django-extra-settings value with `store_setting(name)` or `store_settings(names)`
  (`src/core/store_settings.py`), never `Setting.get` with a literal default. Defaults live only in
  `settings.EXTRA_SETTINGS_DEFAULTS`, and an undeclared name raises.
  - Validate on save with a `"validator"` path on the declaration, not by replacing a bad value on read.
  - A structured setting is a serializer in `src/core/store_setting_shapes.py` (`STRUCTURED_SETTINGS`). It validates
    the save and describes the typed value `GET /settings/public` serves, so never hand-write a validator or a
    client parser.
  - The Greek and English text an owner reads goes in `src/admin/setting_texts.py`, never in a store's row.
  - Tests patch `extra_settings.models.Setting.get` or write rows, never a module's own reader.
- **Store features** ([`docs/store-features.md`](../../docs/store-features.md), `src/tenant/features.py`): read it before
  you add a switch a client has to honour. Declare a feature-owned admin page or inline in `src/admin/features.py`.
- **Store texts** ([`docs/store-texts.md`](../../docs/store-texts.md)): read it before you touch `src/texts/` or add a
  text surface such as emails. `src/texts/services.py` is the only writer.
- **Referral rewards** ([`docs/loyalty-referrals.md`](../../docs/loyalty-referrals.md), `src/loyalty/referrals.py`): read
  it before you touch `process_order_points`, `reverse_order_points` or what deleting an account leaves.

## Content

- **Page builder** ([`docs/builder/index.md`](../../docs/builder/index.md), `src/builder/`): read it before you touch it
  or add a block rule. Without the storefront's catalogue nothing saves, and `src/builder/services/` is the only
  writer.
- **Forms** ([`docs/builder/forms.md`](../../docs/builder/forms.md), `src/builder/forms.py`, `src/forms/`): read it before
  you add a field, a limit or a destination for an answer. Block types and setting names are a contract with the
  storefront, and `src/forms/answering.py` is the only writer.
- **Rich text** ([`docs/rich-text.md`](../../docs/rich-text.md)): every admin-authored HTML column is a `RichTextField`
  (`src/core/fields/rich_text.py`).
- **YouTube embeds** ([`docs/youtube-videos.md`](../../docs/youtube-videos.md), `src/videos/`): YouTube's developer
  policies bind every page that embeds a video. A serializer whose `translations` carry rich text mixes in
  `EmbeddedVideosMixin`, and a test fails one that does not. Keep `src/core/utils/embeds.py` equal to the
  storefront's `parseYouTubeEmbed`.
- **Blog related posts** ([`docs/blog-related-posts.md`](../../docs/blog-related-posts.md)): read it before you touch
  `src/blog/strategies/`.
- **Redirects** ([`docs/redirects.md`](../../docs/redirects.md), `src/redirects/`): read it before you touch either side.
  The source and target forms are shared with the storefront (`tests/fixtures/redirects/redirect-cases.json`).
- **IndexNow** ([`docs/indexnow.md`](../../docs/indexnow.md), `src/indexnow/`): read it before you change how a product,
  post, category or builder page is announced.

## Email

- **Pipeline** ([`docs/emails/index.md`](../../docs/emails/index.md), `src/emails/`): read it before you add or change an
  email. Each app declares its types in `src/<app>/emails.py`, and the goldens in `tests/integration/emails/golden/`
  stay equal. Only `emails.transport` builds and sends, and a test fails any other module.
- **Order emails** (`src/order/emails/`): an `EmailType` with `build_context` and `sample`. The task calls
  `send_email`, the preview calls `emails.render.render`, so no task builds its own message.
  - What stops a second send is `EmailClaim` ([email claim](../../docs/order/email-claim.md)), never a task's own
    flag. Staff send again through `order.communications.send_again` ([email again](../../docs/order/email-again.md)).
  - The subject is a msgid on the type. Read translated rows inside the builder's `translation.override`: parler
    fixes a model's language when it is created.
- **Marketing mail** is a `Kind.MARKETING` type with a `basis` (`MarketingBasis`), and `EmailOptOut` is its one
  opt-out gate, read by `send_email`. No task filters on `UserAccount.marketing_opted_out_at`. Only
  `user.services.subscription` lifts an opt-out. Read
  [`docs/order/emails-and-notifications.md`](../../docs/order/emails-and-notifications.md) §6 before you touch product
  alerts or opt-outs.
- **Transactional email rendering** (`src/core/templates/emails/**`): an admin-authored HTML field renders as
  `{{ field|safe }}` in `.html`, after `core.utils.sanitize.resolve_relative_urls` in the context. In `.txt` use a `<field>_text` built in
  the context with `unescape(strip_tags(field))` (`order.emails.customer._pay_way_rich_text`). A `.txt` body renders
  without autoescaping. Escaping the HTML field shows literal tags to the customer.

## API, security and files

- **Errors** ([`docs/error-contract.md`](../../docs/error-contract.md)): read it before you add a `ValidationError` or
  `APIException` a client reacts to. Codes go in `code=`, never through `_()`.
- **Client IP** ([`docs/client-ip.md`](../../docs/client-ip.md)): never read `REMOTE_ADDR`, `X-Forwarded-For` or
  `X-Real-IP` to identify a caller; use `edge_client_ip(request)` or `client_ip_or_peer(request)`. Read it before you
  touch throttles.
- **Someone else's URL** ([`docs/safe-fetch.md`](../../docs/safe-fetch.md)): never `requests.get` a provider- or
  merchant-supplied URL; use `safe_fetch(url, max_bytes=...)`.
- **Image uploads** ([`docs/image-uploads.md`](../../docs/image-uploads.md), `src/core/uploads.py`): every upload passes
  `validate_servable_image`. The byte caps and pixel limit are the media service's, vendored and drift-checked;
  never write them a second time. Read it before you add an upload path or a size limit.
- **Unused files** ([`docs/unreferenced-files.md`](../../docs/unreferenced-files.md)): **never delete a replaced file by
  hand**, because rows share files; the weekly sweep does it. Profile photos are the exception
  (`src/user/services/photo_removal.py`, [`docs/gdpr-erasure.md`](../../docs/gdpr-erasure.md)). A new public file field
  uploads below `uploads/`; a document to keep uses private storage. A column of a new database type stops the sweep
  until it is classified in `src/core/unreferenced_files.py`.
- **allauth schema** ([`docs/allauth-schema.md`](../../docs/allauth-schema.md)): regenerate `allauth-schema.yml` after you
  touch `TenantHeadlessAdapter`, `ACCOUNT_SIGNUP_FIELDS`, the signup form or bump allauth.
- **Staging anonymisation** ([`docs/staging-anonymise.md`](../../docs/staging-anonymise.md)): give a new model a `Scrub`,
  `Delete` or `NOT_PERSONAL` entry in `src/devtools/anonymise/rules.py`, and a new email, phone or IP field a rule or a
  `NOT_PERSONAL_FIELDS` reason. A test fails until you do.

## Model and admin conventions

- **Translations:** models with translated text use `core.models.TranslatableModel`; languages are `el` (default) and
  `en`. Read a text with `safe_translation_getter(field, any_language=True)`. A `__str__` has words for a row without
  one. Factories create all languages.
- **Translation cache:** `PARLER_ENABLE_CACHING` is off, because parler's copy costs more than the row it saves. So
  prefetch every listed translated row with `with_translations()`. In the admin, `BaseModelAdmin` prefetches the
  model's own, and `prefetch_translations` names related ones (`tests/unit/admin/test_changelist_query_growth.py`).
  List-filter dropdowns use `admin.filters.RelatedDropdownFilter`, never Unfold's.
- **Annotated counts:** a model property reads the annotation from `__dict__` first. Never add an aggregate join to a
  queryset that carries `with_offer_kind`: the promotion subplan then runs once per joined row. Count with
  correlated subqueries (`src/product/managers/product.py`,
  `tests/unit/product/managers/test_product_count_annotations.py`).
- **Search index:** a model inherits `IndexMixin` with `MeiliMeta(IndexMixin.MeiliMeta)`. `meili_filter()` decides what
  is indexed, `get_additional_meili_fields()` adds computed fields.
- **Others:** audit history is django-simple-history; category trees are django-mptt; money is django-money
  `MoneyField`, EUR by default.

## Platform documentation

Architecture, multi-tenancy, flows and operations are in `grooveshop-docs/src/dev/`, and the admin guide in
`grooveshop-docs/src/admin/`. This repository's `docs/` is copied into that site at build time, so edit it here.
A behaviour change that a docs page describes ships with that change.
