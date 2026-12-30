# Order system: what an order records when it is created

Part of the order reference. [`docs/order/index.md`](index.md) lists every file
and says which file holds each § number used here.

## 3.4 Acquisition source (`src/order/checkout/attribution.py`)

Every order created by either checkout path gets exactly one
`OrderAttribution` row (`src/order/models/attribution.py`, one-to-one,
`related_name="attribution"`), written by `OrderAttributionService.record`
(`src/order/checkout/attribution_service.py`) right after `Order.objects.create` inside the
creation transaction. A checkout order with no signal at all gets a
`direct` row, so for checkout orders **no row** means placed before the
table existed (`0059_orderattribution`, no backfill), never "direct".
Orders made outside checkout — the demo seed (`src/devtools/demo_account/seeding.py`,
`bulk_create`) and the test factories — have no row either.

- **Input.** `OrderCreateFromCartSerializer.attribution`
  (`OrderAttributionInputSerializer`, write-only, optional): `utm_source`,
  `utm_medium`, `utm_campaign`, `click_ids` (parameter NAMES from
  `CLICK_ID_PARAMS`, never values), `referrer`, `landing_path`, and
  `agent_protocol` (`ucp`/`acp`/`mcp`). The agent gateway sets it, and
  `OrderAttributionService.input_from_request` (`src/order/checkout/attribution_service.py`)
  believes it only when the request also carries the
  gateway's shared secret, which it sends as `X-Internal-Gateway` on
  every call (`is_gateway_caller`, `src/tenant/internal.py`);
  from anyone else it is dropped and the order is
  classified from its other signals.
  `input_from_request` adds the request's `User-Agent`,
  which the Nuxt order proxy relays from the shopper
  (`clientIdentityHeaders`). Content is never refused, only shape: a
  checkout must not fail over a strange referrer.
- **Classification.** `classify()` is pure (no ORM, no request).
  First match wins: agent protocol → `utm_source` (`paid` when
  `utm_medium` matches GA4's paid rule or a paid click id is present,
  else `campaign`) → click id (`fbclid` is `social`, the rest `paid`;
  an Instagram in-app UA turns `fbclid` into `instagram`) → known
  referrer host (`KNOWN_SOURCES`) → in-app browser UA marker → any other
  external referrer (`referral`, the host as source) → `direct`. The
  store's own domains (`tenant_domain_set`) are never a referrer, so a
  return from a hosted payment page cannot become a source.
- **Stored.** `source_type` (`OrderSourceType`,
  `src/order/enum/attribution.py`),
  `source` (a registry key, the referrer host or the raw `utm_source`;
  empty for direct), `medium`, `campaign`, `referrer_host` (host only,
  no path or query), `landing_path` (path only). Every column is capped
  in `classify()`, not by the serializer.
- **Read.** `OrderSerializer.attribution` (`source_type`, `source`,
  `medium`, `campaign`; null without a row) on list and detail, loaded by
  `OrderQuerySet.with_attribution()`. API filters on `/order`:
  `source` (iexact on `attribution__source`) and `sourceType`
  (`src/order/filters.py`).
- **Newsletter campaigns.** `OrderQuerySet.from_campaign(id)` finds the orders of a
  campaign's links by the id its `utm_campaign` starts with: the campaign's report
  ([`docs/newsletter.md`](../newsletter.md)) and the order list's
  `NewsletterCampaignFilter` read it.
- **Admin.** `OrderAdmin.order_source` (badge coloured by
  `ORDER_SOURCE_TYPE_VARIANT`, `src/admin/displays.py`), the
  `attribution__source_type` and `OrderSourceFilter` filters, six
  read-only `attribution_*` fields in the "Additional Information" tab,
  and the dashboard's "Where orders come from" card
  (`src/admin/dashboard/store/queries.py: order_sources`, drawn by
  `widgets.py: StoreOrderSources`; the dashboard's selected period, top
  five as shares plus "Other", orders without a row left out).
  `source_label()` turns a stored `(source, source_type)` into the name
  staff read.
- **Trust.** Every input but the agent protocol is shopper-controlled,
  so the row is analytics only and never an authorisation or pricing
  signal. The agent source type is the one verified claim (see Input).
- **Cart first touch (`cart.CartAttribution`).** The cart records where
  its shopper came from too, because that is often not where they
  checked out ("checkout from Google, cart started from Instagram").
  `OrderAttribution` and `CartAttribution` share their columns through
  the abstract `AcquisitionSourceModel` (`src/order/models/attribution.py`).
  `POST` and `PUT /cart/item` take the same optional write-only `attribution`
  object as order create (`OrderAttributionInputSerializer`, the same
  shape and rules, `agentProtocol` believed only with the gateway
  secret). `CartAttributionService.capture` (`src/cart/services.py`) is the
  one entry point, called BEFORE the line is written, by every path that
  can take a cart from no lines to some: the add itself (a new cart, or a
  refill after the shopper emptied it), a whole new list (`CartLines.replace`,
  before any line goes, so a cart whose every product the list changes keeps
  its source; an empty list records none), `OrderReorder.reorder_to_cart`
  (the request's own signals: a reorder carries no capture) and the
  guest-to-account `merge_carts`. An empty cart takes the touch,
  replacing an earlier fill's; a cart holding lines keeps its own, so a
  second add never overwrites it; the merge carries the guest cart's
  touch over only when the guest contributes a line and its touch is
  earlier than the account cart's (or the account cart has none).
  An add or a list with no `attribution` object is
  classified like an order with no signal: from the shopper's
  `User-Agent` (an in-app browser names itself there), else `direct`.
  So every cart filled since `0015_cartattribution` has a row, the agent
  gateway's and the storage-blocked storefront's included, and **no row
  means only** a cart from before that migration (not backfilled: the
  first touch was never stored) or one that never held a
  line, never "direct". A guest cart from before it that is merged into
  an account cart brings no source, so the merged cart has none either.
  The cart response does not expose it; the storefront never reads it.
- **Cart source on the order.** The cart is deleted once its lines
  become an order (`order.payments.cart_clear`), so order creation copies
  the cart's first touch into `OrderAttribution.cart_source_type` /
  `cart_source` (`OrderAttributionService.record(..., cart=cart)`), next
  to the checkout source on the same row. Empty strings mean the cart
  had none recorded, not "direct". Not exposed on the order API.
- **Cart admin.** Carts show an "Order source" column and filters
  (`attribution__source_type`, `CartSourceFilter`), built on the same
  `AcquisitionSourceFilter` (`src/admin/filters.py`) as `OrderSourceFilter`,
  and a "Checkout" filter ("Checkout started, awaiting payment") for a
  live cart whose checkout already created an order in
  `awaiting_online_payment_q`. The order is found through
  `metadata["cart_snapshot"]["cart_uuid"]` in one correlated subquery on
  the changelist queryset. There is no column for it: the state lasts
  only while the hosted payment is open, so a column was blank on
  nearly every row. The filter is named apart from the idle "Abandoned"
  cart type. The order list adds a "Cart source"
  column, filters (`attribution__cart_source_type`,
  `OrderCartSourceFilter`) and change-form fields next to the order
  source: conversion by cart source is read from the orders list.
- **Erasure.** Both rows store a channel name, a medium, a campaign, a
  referrer host (no path or query) and a landing path (no query), all
  capped. They hold no account identifier, but `source`, `medium`,
  `campaign` and `landing_path` are whatever the shopper's link carried,
  so a hand-typed link can put personal text in them; nothing scrubs
  that. Erasure treats them as follows. `CartAttribution` cascades with
  its cart, and so with the account. `anonymise_and_delete_user` does
  not touch `OrderAttribution`: the order is kept as the store's
  record, and its attribution row stays with it, `source`,
  `landing_path` and the copied `cart_source_type` / `cart_source`
  alike (`test_the_cart_source_goes_with_the_cart_and_the_order_keeps_its_own`
  pins this). Neither row is in the data export. The privacy policy says
  what the two rows hold, why, on what basis and for how long
  (`PRIVACY_ORDER_ATTRIBUTION`, `src/page_config/legal_texts.py`): a change
  here changes that text too.

Adding a known channel is one `KnownSource` entry (and, for a new
click-id parameter, one `CLICK_ID_PARAMS` entry, which changes the
generated `ClickIdsEnum` the storefront's capture is typed against —
regenerate the schema on both sides).

## 3.5 VAT on an order (`OrderItem.vat_rate`, `src/order/accounting/taxation.py`)

Prices on an order are VAT-inclusive. The VAT inside them is backed out
at **the rate the line was sold at**, which the order records and the
catalogue can no longer change.

- **The snapshot.** `OrderItem.vat_rate` is written when the line is
  created. Both checkout paths pass `cart_item.vat_percent` (the rate the
  cart backed the line's price out of, wholesale prices included), a
  promotion gift line passes its product's, and `OrderItem.save()`
  snapshots the product's current rate for every other writer (the order
  item admin and API, scripts); `bulk_create` skips `save()`, so
  `src/devtools/demo_orders.py` passes it itself. The column has
  `db_default=0` only so the release still serving during a rollout can
  keep inserting. Every product has a `Vat` row (`Product.vat` is NOT
  NULL, see `docs/product-pricing.md`), so no line is sold at a missing
  rate.
  The item admin cannot add a line (§3.7) and keeps the rate editable, so
  staff can correct a wrong snapshot, until the order's invoice carries a
  myDATA MARK; from then on it is read-only, because the registered
  document can no longer change. A correction rewrites the order's
  `OrderVatLine` rows (`write_vat_lines`), which the turnover report
  reads.
- **Nothing reads `product.vat` for an order again.** `src/order/accounting/invoicing.py`,
  `src/order/accounting/receipt_render.py` and `src/order/accounting/mydata/builder.py` get their lines from
  `order.accounting.taxation.order_vat_lines`, which reads `item.vat_rate`. Editing
  a `Vat` row, or moving the product to another, changes neither the PDF nor
  the myDATA payload of an
  existing order. Regenerating a not-yet-registered invoice therefore
  keeps the original rates too. Lines that predate the column were
  backfilled (`0065`) from their product's VAT at deploy time, which is
  what the documents used before the snapshot existed.
- **Where a discount lands.** A monetary discount (promotions + the
  loyalty redemption) reduces the taxable value of the lines it was
  granted on, not of every line: a coupon for the 13% food category must
  not be booked against a 24% line. `PromotionEngine` reports it:
  `promotion.engine.stacking.settle` decides which promotions hold each cart line
  and what each takes off it ([`docs/promotions.md`](../promotions.md)); an amount
  given once is split with
  `order.checkout.discounts.allocate_capped`, the one largest-remainder rule (cent
  exact, no line pushed below what is left of it). It exposes the result
  as `AppliedPromotion.line_amounts` / `CartDiscountResult.line_discounts`
  (cart item pk -> amount). The cart preview (`Cart.vat_after_discount`),
  the quote and order creation all read the same
  evaluation. Checkout (`CheckoutOrderFields._snapshot_line_discounts`) freezes each line's share on `OrderItem.discount_allocation`
  (the whole line, not per unit) exactly as it freezes `vat_rate`; the
  loyalty redemption is order-wide and is spread over the value left on
  every line. Its amount is rounded to the cent once, where it is priced
  (`LoyaltyService._validate_and_price_redemption`, half up), so the
  quote, the order's `loyalty_discount` and the lines' shares are one
  figure: unrounded, 103 points at 200 a euro (0.515) were 0.52 on the
  order and 0.51 over its lines, and the VAT lines could not be written
  (`spread_by_remaining_value`; the standalone
  `/loyalty/redeem` endpoint does the same on an existing pending
  order). Gift-card amounts are payment and never allocated; a staff-added
  line carries none; a free gift has no value to carry any.
  `order.checkout.discounts.discounted_line_gross` reads the snapshots and raises
  when they do not add up to the order's discount (capped at its goods): a
  document on such lines would bill a total the customer never owed. That
  is the state of an order that has no allocation, or one whose discounted
  line staff deleted.
- **Orders without a snapshot.** `order` 0072 adds the column
  (`db_default` 0, currency column added with the `docs/migrations.md`
  money recipe) and 0073 gives every existing discounted order the
  proportional allocation (`heal_discount_allocation` in
  `src/order/discount_snapshot.py`): a `PromotionRedemption` row records the
  promotion and its amount but not the lines, and the promotion may have
  been edited since,
  so proportional, the rule every existing document was issued under, is
  the only honest reconstruction. `Invoice` rows are never touched, and
  one with a MARK is frozen anyway. `manage.py heal_discount_allocation
  --all-tenants` applies the same allocation to any discounted order still
  without one (idempotent: an order whose lines carry any allocation is
  skipped). The invoice task fails loudly on such an order until then and
  retries.
- **Shipping and the payment-method fee.** Incidental costs the seller
  charges the customer belong to the taxable amount of the goods they
  accompany (VAT Directive 2006/112/EC art. 78(b); Greek VAT Code, Law
  5144/2024, art. 24(4)(a) — art. 19 of the repealed Law 2859/2000), so
  they take the goods' rate. A basket that mixes rates has no single
  rate for them: each charge is split over the rates in proportion to
  the value of the goods charged at each, i.e. after their discounts
  (`_rate_weights` over `discounted_line_gross`; AADE circular Εγκ.
  10/1987 Π.4336/3162: incidental costs follow "την αξία των αγαθών";
  units when the goods are free; largest remainder, so the shares add
  up to the cent) and every share is taxed at its own rate. A
  single-rate basket puts 100% on that rate. There is no order-level
  "shipping VAT rate" to store: the split is a function of the
  snapshotted lines and the two amounts, and a stored copy could only
  disagree with the lines when staff edit them. A charge on an order
  with no goods (only reachable by staff deleting every line) raises,
  since no rate can follow nothing and a guessed one would be a wrong tax
  document. Every caller already surfaces it: `generate_order_invoice`
  logs and retries, then raises and marks the order if it still has no
  receipt ([L11](fiscal-receipt-canceled.md)). The admin regeneration
  action shows the message, and `submit_document` records a `BUILD` failure.
- **One computation, two documents.** Every line is split into a net
  rounded half-up to the cent and the VAT left of its gross, so each line
  adds up to what was charged, then summed
  (`order.accounting.taxation.split_gross`). `Invoice.subtotal`, `.total_vat`,
  `.total` and the PDF's VAT breakdown are sums of those lines, and the
  myDATA `invoiceDetails` / `invoiceSummary` are the same lines, so they
  agree to the cent for any order
  (`tests/unit/order/test_invoice_mydata_agreement.py`). The cart's
  `vat_after_discount` rounds the same way. `Invoice.shipping` and
  `.payment_fee` are the gross amounts, printed as reference rows;
  net + VAT is the whole document.

## 3.6 Legal acceptance (`OrderLegalAcceptance`, `LegalDocumentVersion`)

An order records the version of the store's terms of use and privacy
policy in force when it was placed (`CHECKOUT_CONSENT_SLUGS` in
`src/page_config/legal_documents.py`): placing it accepts the terms, and
the privacy policy is the information GDPR art. 13 requires at
collection, recorded so the order shows what its buyer was told.
`OrderCreateFromCartSerializer.terms_accepted` (write-only boolean) says
so; `false` is refused with `terms_not_accepted`. The view resolves the
acceptance (`OrderLegalAcceptanceService.accept`,
`OrderCreateMixin._legal_acceptance`) first, before it validates the rest
of the body or looks the cart up, and order creation stores it
(`OrderLegalAcceptanceService.record`, `src/order/checkout/legal_acceptance.py`) right after
the attribution, inside the creation transaction: one
`OrderLegalAcceptance` row per document, and `Order.terms_version` pointing
at the terms of this placement.

- **A resumed order.** Resuming the unpaid order of the same checkout
  (`src/order/checkout/same_checkout.py`) records the acceptance again: a text
  the order already recorded keeps its row, a new text (an edit, or another
  language) gets one, and `Order.terms_version` moves to this placement's
  terms. The rows are every text the buyer accepted for the order; a row is
  reused when the same text comes back (English, Greek, then English again),
  so their times cannot tell which one the order was finally placed under,
  and the confirmation's terms PDF reads `Order.terms_version`.

- **Which text.** `LegalDocumentVersion.objects.in_force(slug, language)`
  (`src/page_config/models.py`) snapshots the `ContentPage` translation in the
  order's language (`active_language_code`, what `Order.language_code`
  stores), exactly that language and only while the page is `published()`
  (a page scheduled for later is hidden), its generated blocks filled in
  with the store's facts of that moment
  (`legal_disclosures.served_body`, `src/page_config/legal_disclosures.py`),
  so the version
  holds the services and recipients the buyer was shown. A version is
  the title and body keyed by `legal_text_hash`
  (SHA-256 of the JSON pair, so no separator can move between them):
  reused while the text stays the same, a new row once the merchant edits
  the page or the store's setup changes a generated block, and never changed or deleted (`PROTECT` from both the
  acceptance and the page). The admin shows the order's acceptances inline,
  and every version read-only under Content → Accepted legal texts.
  `LegalDocumentVersion.objects.in_force` and the content page's response
  read a text through one function, `served_text`, so what a page serves and
  what an order records are the same title and body.
- **The text the buyer was shown** (#1140). The storefront caches a content
  page (ten minutes, then served stale while it revalidates) and the agent
  gateway links it, so a buyer can read a text that an edit, or a store
  change that rewrites a generated block, has since replaced. The content
  page's response (`ContentPageDetailSerializer.content_hashes`, on the wire
  `contentHashes`) carries, for a page in `CHECKOUT_CONSENT_SLUGS`, the
  `legal_text_hash` of the text it serves in each language, keyed by
  language code; any other page has `null`. A language whose served body
  shows nothing (`legal_disclosures.is_text`: an emptied editor body is
  `<p>&nbsp;</p>`, and a body holding only a marker whose block renders
  nothing is empty once served) is left out: it has no text to accept, and
  `translatedLocales` (detail and list) does not name it either. The body
  served is always the served one, text or not, so a marker's note for the
  merchant never reaches a shopper. The request
  sends back what it showed: `legalDocuments: [{slug, contentHash}]`
  (`ShownLegalDocumentsSerializer`,
  `src/order/serializers/shown_legal_documents.py`), the hash of the
  order's language, each of `CHECKOUT_CONSENT_SLUGS` once. An entry is
  refused 400 under `fields.legalDocuments.<index>`: a `slug` or
  `contentHash` left out `required`, one that is null `null`, a slug
  outside them `invalid_choice` (the empty one included), an empty hash
  `blank`, any other hash that is not a string of 64 lowercase hex digits
  `invalid` (compared as sent: never trimmed, never a number read as
  digits; one holding a NUL character or a lone surrogate gets DRF's
  `null_characters_not_allowed` or `surrogate_characters_not_allowed`
  beside it), a null entry `null` (the index holds `[{code: "null"}]`),
  and any other entry that is not an object (a number, a string, a list)
  `invalid` under the index's `nonFieldErrors`. The list is required and
  refused under `fields.legalDocuments`: left out `required` (judged before
  the rest of the body, so nothing else is reported and nothing is written),
  null `null`, a slug named twice `legal_document_repeated`, one left out
  (an empty list included) `legal_document_missing`. A form or multipart body names them by
  index (`legalDocuments[0]slug`, `legalDocuments[0]contentHash`); any other
  key for the field (`legalDocuments` holding JSON, `legalDocuments[]`) is
  refused 400 `not_a_list` instead of reading as no field
  (`ShownLegalDocumentListSerializer`). `OrderLegalAcceptanceService.accept`
  compares each with the version in force in the order's language. It is
  the first thing order creation judges once a repeat of an agent checkout
  has been answered with its order: `legalDocuments` is validated alone,
  before the rest of the body (whose pickup point can make the carrier's
  catalogue resync) and before the cart is looked up (which merges a guest
  cart into a signed-in buyer's, with its stock holds, and records the
  cart's activity), so a resumed order is judged too. A difference answers
  **409** `{detail, error: {type:
  "invalid_order_data", documents: [slug, ...]}, code:
  "legal_document_changed"}`, naming every text that changed in
  `CHECKOUT_CONSENT_SLUGS` order, and writes nothing else: no order, no
  acceptance, no payment, no cart, stock hold or catalogue change. The
  client shows the texts again (fetched fresh) and places the order with
  their new hashes. The version rows the comparison resolved stay: they are
  the texts in force, shared by every acceptance of them. The order-create
  throttles run before any view code, so a refused request counts against
  them as any other. A Django release can also change a generated block
  without a store write, leaving cached content-page responses with old
  hashes until they expire. An operator runs
  `uv run python manage.py purge_changed_content_pages --all-tenants`
  (`src/page_config/management/commands/purge_changed_content_pages.py`)
  after a deploy. It compares each store's `served_content_page_versions()`
  against the last recorded map in the store's cache. When the map is
  missing or differs, it purges `ContentPage`'s surfaces in-process through
  `CacheService.purge` and records the new map only once the purge returns
  with no failed surface.
  It prints `purged (no record)` for a missing map or
  `purged (pages changed: <n>)` for a changed map, counting each page once
  across translations.
  The Cloudflare edge purge is the one part left to a later step:
  `CacheService.purge` queues it via `core.cache.edge.schedule_purge`.
  If a database error prevents reading a store's pages, Redis refuses a
  map read or write, a surface fails or the purge raises, the command
  reports the failure on stderr and continues checking the other stores.
  It lists all failed stores and exits with code 1 after the last check.
  The next run purges again wherever the map is missing or differs.
  Exit code 3 (`NO_ACTIVE_TENANTS_RETURNCODE`) means `--all-tenants`
  matched no active store, so nothing was checked and nothing failed. No
  deploy hook runs it yet.
  - **A code, not an enum value.** As `cart_changed`,
    `legal_document_changed` is sent under `error.type`
    `invalid_order_data` (`order.enum.create_error.LEGAL_DOCUMENT_CHANGED_CODE`)
    until the storefront and the gateway in production list it.
  - **Required.** A request without `legalDocuments` is refused like any
    other missing field, with no fallback to the texts in force: an order
    records only texts its buyer was shown. The storefront sends it on
    every order, and so does the agent gateway (an empty list when its
    render read none, refused `legal_document_missing`).
- **How.** `source` is `agent_checkout` when the request carries the
  agent gateway's shared secret (`X-Internal-Gateway`,
  `is_gateway_caller`), whose UCP/ACP checkouts link both documents for
  the agent to present; any other caller is `checkout_consent`: the
  shopper placed the order with the storefront's terms notice, which links
  both documents, shown beside the order button.
- **No text, no order, no payment.** A document with no published text
  that shows something in the language (`is_text`) raises
  `LegalDocumentUnavailableError`. The storefront's legal route shows
  such a language another language's text, the store's default first
  (`useLegalPage`), or 404s a page with no text in any: either way the
  buyer read no text in the order's language, and checkout never records
  a text in another language than the order's, so nothing was accepted.
  `contentHashes` has no entry for that language either. Order
  creation answers 409 `legal_document_unavailable` (`error.document`
  names the slug), logs an error and creates nothing. Every order is
  created before its payment ([§3.1](creation.md)), so no money moves for
  an order Django would refuse.
  A store does not get there by an edit: `src/page_config/legal_guard.py`
  refuses, in the admin and the staff API, unpublishing, scheduling,
  renaming, emptying a served language or deleting a legal page.
- **Every order.** `terms_accepted` is required, and
  `create_order_from_cart` takes the resolved `LegalAcceptance` as a
  required argument, so
  no order is created without both rows. Orders placed before the field
  existed (`0092_legal_acceptance`, no backfill) have none, and orders
  placed before `Order.terms_version` existed (`0134`) got it from their
  rows (`0135`): the terms row in the order's language, then the latest by
  time and id. An order with no rows has none.

## 3.7 A placed order's lines are a record (`OrderItem.product_name`, `OrderItem.sku`)

A line's product, quantity and price decide `amount_due`, the VAT lines the
turnover report reads (`OrderVatLine`, written once at checkout by
`order.vat_snapshot`), the invoice and the stock taken. Nothing recomputes
those when a line is edited, so no admin surface edits one:

- **The admin.** `OrderItemInline` is read-only, with no add and no delete
  (`max_num = 0`, `can_delete = False`). `OrderItemAdmin` shows the product,
  quantity, price and the restock counters read-only, and offers neither add
  nor delete; staff can still annotate a line and correct its VAT rate (§3.5).
  The admin has no "Add order" (`OrderAdmin.has_add_permission`), and an
  order's amounts are read-only on its form (`shipping_price`, `amount_due`,
  like the discounts and the gift-card amount; `payment_method_fee` is not on
  the form): an order is placed by checkout, which prices it, takes the
  stock, reserves the discounts and writes the VAT lines, and nothing
  recomputes any of that when one number is edited. The one change made to a
  line after checkout is a restock (`OrderItem.refund`, the order's "Restock
  returned items" action, or `POST order-items/<id>/restock`).
- **Nothing deletes an order** (#1484). It is a fiscal record, and deleting it
  would leave its stock taken, its payment unrefunded and its voucher open at
  the courier. The API has no `DELETE /order/{id}` (405 for everyone:
  `OrderViewSet.get_permissions`), the admin no delete
  (`OrderAdmin.has_delete_permission`), and erasure clears the personal data
  and keeps the row. Both `Order.delete()` and `OrderQuerySet.delete()` raise
  `OrderDeletionError`. Cancel an order that is not to go on ([§7](cancel.md)).
  The demo tools remove fixture and visitor orders through
  `devtools.demo_orders.delete_demo_orders`. It takes any order of a demo
  store (`Tenant.is_demo`) and, in every other store, only orders that all
  carry the review seeder's `ORDER_MARKER`; one other order refuses the whole
  call. `seed_all --reset` and `--reset-apps` refuse a store with such an
  order before they delete anything.
- **The API.** `order-items` is read-only: `GET` list and detail and the
  staff restock are served; there is no `POST`, `PUT`, `PATCH` or `DELETE`,
  which could swap a line's product or change its quantity and leave the
  snapshot, `amount_due`, the VAT lines and the stock apart.
- **The snapshot.** `OrderItem.product_name` (the product's name in the
  ORDER's language, `Order.language_code`, else any language it has one in)
  and `OrderItem.sku` are written when the line is created, like `vat_rate`
  and `unit_cost` (`OrderItem.save()` fills them for every writer that does
  not state them; `bulk_create` skips `save()`, so it passes them itself).
  The invoice (`order.accounting.receipt_render._render_items`), the order emails
  (`{{ item.product_name }}`), the admin, the order-item API
  (`productName`, `sku`) and its `product__name` / `product__sku` filters
  read the snapshot, never the product, so renaming or re-coding a product
  cannot rewrite a receipt, an email or a history already issued. The
  nested `product` object of the order API is still the live product (the
  storefront links to it); a consumer that prints the name of a placed
  line reads `productName`.
- **The columns.** NOT NULL with `db_default=''` from the start
  (`order` 0100), so nothing is tightened in a second release. Migration
  0101 copies the current product into every existing line;
  `manage.py backfill_line_snapshots --all-tenants` (the same idempotent SQL,
  `src/order/line_snapshot.py`) fills any line whose columns are still
  `''`: until it has run, a confirmation, payment or shipping email for
  such a line prints a blank product name, and its invoice a blank name and
  SKU. There is no fallback to the live product: the gap is closed by the command,
  never by reading the product again. The name is chosen as a new line
  chooses it (`product_name_for`): the order's language, then the next
  language of its parler fallback chain, then any language the product has.
