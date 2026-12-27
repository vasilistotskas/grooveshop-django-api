# Search API

Meilisearch-backed search over products and blog posts, plus click
attribution, trending queries and per-store analytics.

**Source of truth:** `src/search/views/`, `src/search/params.py`, `src/search/serializers.py`,
`src/search/middleware.py`, `src/meili/querysets.py`, and the generated
`schema.yml`. Where this page and the code disagree, the code wins.

## Conventions

- **Response bodies are camelCase.** `CamelCaseJSONRenderer` is the global
  default renderer, so a serializer field `estimated_total_hits` goes out as
  `estimatedTotalHits`. A leading underscore is mangled by the renderer
  (`_formatted` would go out as `Formatted`), which is why the search
  serializers expose Meilisearch's `_formatted` / `_rankingScore` /
  `_matchesPosition` as plain `formatted` / `ranking_score` /
  `matches_position` fields.
- **Query parameters accept either spelling.** `CamelCaseMiddleWare`
  underscoreizes `request.GET`, so `languageCode` and `language_code` both
  reach the view. The schema advertises the camelCase form.
- **Base URL** is `/api/v1` on the store's own API host. Never hardcode a
  merchant's domain; `webside.gr` is tenant #1's, not a platform default.
- Languages: `el` (default) and `en` (`settings.LANGUAGES`); any other `languageCode` is a 400.

## Endpoints

| Endpoint | Method | Permission |
|---|---|---|
| `/api/v1/search/product` | GET | `AllowAny` behind `IsCatalogueEnabled` (404 when the store has the catalogue off) |
| `/api/v1/search/blog/post` | GET | `IsBlogEnabled` (404 when the store has blog off) |
| `/api/v1/search/click` | POST | `AllowAny` |
| `/api/v1/search/trending` | GET | `AllowAny` (`contentType=product` is 404 when the store has the catalogue off) |
| `/api/v1/search/analytics` | GET | `IsStoreStaff` |

`/search/analytics` is **store staff**, not platform superuser: the data is
per-store, and `is_superuser` read on a tenant host comes off a
tenant-schema row (see `is_platform_superuser`).

---

### Product search

`GET /api/v1/search/product`

| Parameter | Type | Required | Default |
|---|---|---|---|
| `query` | string | No | `""` |
| `languageCode` | string | No | — |
| `limit` | integer | No | 20 |
| `offset` | integer | No | 0 |
| `categories` | comma-separated ints | No | — |
| `attributeValues` | comma-separated ints | No | — |
| `brands` | comma-separated ints | No | — |
| `inStock` | boolean | No | — |
| `onOffer` | boolean | No | — |
| `priceMin`, `priceMax` | number | No | — |
| `likesMin`, `viewsMin` | integer | No | — |
| `sort` | string | No | — |
| `facets` | comma-separated strings | No | — |

The three id lists (`categories`, `attributeValues`, `brands`) take at most
100 distinct ids each (`MAX_INT_CSV_ITEMS` in `src/core/api/query_params.py`; a
repeated id counts once, so a mangled link does not empty the listing); more
is a 400 with code `too_many_values`, so a request can never drive an
unbounded filter into Meilisearch.

`categories` stands for each category's whole subtree: the view expands the
ids to every descendant before filtering. `inStock=true` keeps products with
stock above zero. `onOffer=true` keeps the products that are
[on offer](#on-offer), matched against the indexed `on_offer` flag. `false` is
the same as absent; anything but true/false/1/0 is a 400.

Product hits carry the card fields `brandName`, `reviewCount` (approved reviews
only), `createdAt` and `lowStockThreshold`, read from the database like
`categoryName`, so they are never stale. `brand`, `in_stock`,
`discount_percent` and `on_offer` are indexed; after a release that adds an indexed field, run `meilisearch_sync_all_indexes --all-tenants --app product`
(it applies the new filterable attribute and re-sends every document).

Hits, the product feed (`/product/feed`) and the product page carry
`offerKind` too; the product list (a card) does not. See below.

### On offer

One definition, `src/promotion/offers.py`, answers "is this product on offer"
for the search index, the product feed/detail API and the search cards, so the
`onOffer` filter and the badge cannot disagree. `offerKind` is
`"MARKDOWN" | "PROMOTION" | null` (optional in the schema):

- `MARKDOWN` when `discountPercent > 0`. A markdown wins over a promotion: the
  storefront can show the concrete "-20%".
- `PROMOTION` when a live promotion covers the product:
  `trigger = AUTOMATIC` (never a coupon code), `targetScope` PRODUCTS or
  CATEGORIES (a category includes its subtree), benefit PERCENTAGE,
  FIXED_AMOUNT, BXGY or FREE_GIFT, active and inside its window, and below
  `usageLimitTotal` (`publicly_listable`, the filter the `/offers` page uses).
  `excludedProducts` / `excludedCategories` remove a product. Not counted:
  FREE_SHIPPING, ORDER-scope promotions, the reward (gift) side of
  BXGY/FREE_GIFT, and every promotion while `PROMOTIONS_ENABLED` is off.
  `excludeDiscountedProducts` needs no clause of its own: it only drops
  products with a markdown, which are already `MARKDOWN`.
- `null` otherwise.

The kind is a SQL expression (`offer_kind_expression`), annotated as
`Product.with_offer_kind()` for the API and `ProductTranslation`'s bulk indexing
queryset, so it costs no query per row. Products nested in cart, order or
favourite lines carry `offerKind: null`: those payloads are not badge surfaces
and their querysets do not annotate.

**Keeping `on_offer` fresh.** A promotion can change a product's status without
the product being saved, so `src/promotion/offer_sync.py` reindexes the affected
products:

- `src/promotion/signals.py` marks a promotion saved or deleted, its
  `products` / `categories` / exclusion sets changed, or its total usage limit
  reached (or freed). Marks are coalesced in the cache per tenant; one
  `reindex_offer_products_task` runs 15 seconds after the first, whatever the
  number of signals. Removed members are captured before the change, because
  the change takes them out of the scope. A code that is published or withdrawn
  marks its promotion too, for the price record alone: no document changes, so
  only a product whose page shows another price is reindexed.
- A category moved in the tree, or deleted, marks the products of its branch
  when a promotion names or leaves out a category.
- `reindex_offer_window_changes_task` (beat, every 5 minutes, fanned out per
  tenant by `fanout_reindex_offer_window_changes`) reindexes the products of
  promotions whose `starts_at` / `ends_at` passed since the last run (of a
  promotion with a code, those whose page shows another price). The
  cursor is a `core.SweepCursor` row (`src/core/sweeps.py`, durable, unlike the
  cache, which fails open) and only moves after the reindex was dispatched; a
  store's very first run looks back one day.

Flipping promotions off or on (the store's `PROMOTIONS_ENABLED` or the plan's
`promotions_enabled`) queues the store's whole price sweep at once
(`src/promotion/signals.py`), which reindexes every product it changes.

Response is `ProductMeiliSearchResponse`: `queryId`, `relaxedQuery`, `limit`, `offset`, `estimatedTotalHits` and `results`, plus `facetDistribution` and `facetStats` when `facets` was requested.

### Attribute filters and facet counts

`attributeValues` is one flat list of attribute value ids, as the storefront's
filter sidebar sends it. `AttributeSelection` (`src/product/attribute_selection.py`)
groups the ids by the attribute each value belongs to, and that grouping is the
rule: the values of **one attribute are alternatives (OR)**, and **every
attribute with a selection narrows the result (AND)**. With Colour values 10
and 11 and a Length value 20, `attributeValues=10,11,20` means
`(Colour 10 OR 11) AND Length 20`, never "any of the three".

The same class reads the ids for every surface that filters by attribute
value, so they cannot drift: this search (one `attribute_values IN [...]`
clause per attribute; a Meilisearch filter list ANDs its elements) and the
product list's `attributeValue_In` filter (`src/product/filters/product.py`, one
subquery per attribute). The agent gateway's catalogue search never sends `attributeValues`.

An id that belongs to no attribute (a deleted value in a stale link) is kept as
a group of its own that matches no product: the request lists nothing instead
of silently losing the filter, as an unknown category does.

**Facet counts** (`facets=attribute_values`) follow the standard faceted-search
rule: an attribute's own selection must not shrink its own counts, or the
shopper could never see the alternatives to the value they picked, while the
other attributes' selections still do. With Black and 2 m selected, the Colour
values are counted among the products that are 2 m long (Black and White both
appear), the Length values among the Black ones, and an attribute with no
selection among the products matching every selection.

`IndexQuerySet.filter_facet_group` registers each attribute as a facet group.
When the facet is requested, `IndexQuerySet.search` sends one `multi-search`
request with the main query (hits, the other facets, the unselected attributes'
values) and one count-only query (`limit: 0`) per selected attribute with that
attribute's own clause left out, the recipe of Meilisearch's disjunctive-facets
guide. The count queries repeat the main query's text, matching strategy and
locales, so they match the same documents. That is `1 + N` queries in one round
trip, `N` being the attributes with a selection; without a selection, or
without `attribute_values` in `facets`, it stays a single query.

Only an attribute's **unselected** values are read from its count query. A
selected value keeps the main query's count, which already is its count without
its own clause (a product holding it matches that clause either way), and a
sibling that a product holds together with a selected value is replaced by the
count query's wider number.

**The facet value cap.** Every facet returns at most `maxValuesPerFacet` values
(500, `MeiliMeta.faceting` in `src/product/models/translation.py`), taken in ascending
alphanumeric order of the key unless `sortFacetValuesBy` says otherwise.
`attribute_values` lists the values of every attribute side by side, so a
catalogue with more than 500 distinct attribute values loses the rest from
`facetDistribution`: a value past the cap is simply not listed, with or without
a selection. The count queries match more documents than the main query, so
they can hit the cap where the main query does not; that is why a selected
value is counted by the main query and stays listed, and only a sibling can
fall past the cap.

The other facets (`category`, ...) follow every filter, their own included: a
caller that wants a facet's counts without its own selection leaves that
parameter off the facet request, as the storefront does for `categories`.

---

### Blog post search

`GET /api/v1/search/blog/post`

| Parameter | Type | Required | Default |
|---|---|---|---|
| `query` | string | Yes | — |
| `languageCode` | string | No | — (searches all languages) |
| `limit` | integer | No | 10 |
| `offset` | integer | No | 0 |

Always restricted to published posts. There are no `categoryId` or
`publishedAfter` parameters.

---

### Search click

`POST /api/v1/search/click` → **202 Accepted**, body `{"detail": "Accepted."}`

| Field | Type | Required | Description |
|---|---|---|---|
| `queryId` | UUID | Yes | The `queryId` from the search response |
| `resultId` | string | Yes | Product or BlogPost id |
| `resultType` | string | Yes | `product` or `blog_post` |
| `position` | integer | Yes | 0-indexed position in the result list |

---

### Trending searches

`GET /api/v1/search/trending`

| Parameter | Type | Required | Default |
|---|---|---|---|
| `languageCode` | string | No | — |
| `contentType` | string | No | `product` |
| `limit` | integer | No | 8 (capped at 20) |

Most popular queries from the last 24 hours, cached 5 minutes per
`(languageCode, contentType, limit)`.

```json
{
  "windowHours": 24,
  "contentType": "product",
  "languageCode": null,
  "results": [{ "query": "laptop", "count": 152 }]
}
```

---

### Search analytics

`GET /api/v1/search/analytics` — store staff only.

| Parameter | Type | Required | Default |
|---|---|---|---|
| `startDate` | `YYYY-MM-DD` | No | all history |
| `endDate` | `YYYY-MM-DD` | No | now |
| `contentType` | string | No | — (`product`, `blog_post`, `federated`: only on rows an earlier endpoint recorded) |

Both dates are whole days in the server's `TIME_ZONE` (Europe/Athens by
default; there is no per-store timezone), and both are included:
`endDate=2026-03-12` counts every search made on the 12th. A date that is
not `YYYY-MM-DD` (a datetime included) or a `startDate` after `endDate` is
a 400.

Returns `dateRange`, `topQueries` (top 20 with `count`, `avgResults`,
`clickThroughRate`), `zeroResultQueries`, `searchVolume`
(`total`, `byContentType`, `byLanguage`), `performance`, and an overall
`clickThroughRate`.

`performance.avgProcessingTimeMs` is Meilisearch's own engine time, in
whole milliseconds, averaged over the rows in range. It is **not** end-to-end
request latency: it excludes Django, serialization and the network. Where a
zero-result query was retried with its leading word dropped, the row carries
both passes summed.

The engine's timing is deliberately **not** in any search response — it is
handed from the view to the analytics middleware on the request object, so it is not part of this contract. A row with no recorded timing stores `NULL` and is excluded from the average; a range with only such rows reports `0.0`.

---

## Behaviour notes

### Greeklish

Transliteration happens at **index time**, not query time — queries reach
Meilisearch verbatim. Each searchable Greek field carries shadow fields
(`*_greeklish`, `*_greeklish_alt`, and `*_greeklish_variants` on short
fields only), so a Latin-typed Greek word matches the indexed variants
directly. See `src/search/transliteration.py` and the `MeiliMeta` blocks on
`ProductTranslation` / `BlogPostTranslation`. Do not "expand" queries
client-side: Meilisearch's default `last` matching strategy makes the first
word effectively mandatory and only considers the first 10 words.

### Search cutoff

Both indexes set `search_cutoff_ms = 1500` (`src/product/models/translation.py`,
`src/blog/models/post.py`). Meilisearch returns whatever it found within the
budget; the response carries no timeout flag, so a cut-off search is
indistinguishable from a complete one at the API level.

### Errors

Failures are plain DRF `ValidationError` responses — HTTP 400 with a
field-keyed body, camelized like any other response. There is no error-code
envelope.

`limit` and `offset` are whole numbers from 0 up to 2^63 - 1 (`core.utils.ids.MAX_ID`):
Meilisearch takes any unsigned 64-bit value and clamps both to the index's
`maxTotalHits`, so a larger number, or one that is no integer, is this 400 and
the engine is not called. The largest value the API accepts is answered by the
live engine (`tests/integration/search/test_search_numbers_live.py`).

```json
{ "limit": ["Must be a valid integer."] }
{ "languageCode": ["Invalid language code."] }
{ "error": ["Search failed. Please try again later."] }
```

### Rate limiting

The search, product, blog and trending endpoints carry
`SearchThrottle` (scope `search`); `/search/click` carries
`SearchClickThrottle` (scope `search_click`), a budget of its own so clicks
cannot starve searches. Both are per user or IP
(`src/search/throttles.py`), and the global `anon` / `user` daily throttles
apply on top. `/search/analytics` has only the global DRF defaults. Rates
live in `settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]`, all disabled
when `DEBUG`. DRF returns
`429` with a `Retry-After` header — no `X-RateLimit-*` headers are emitted.

## OpenAPI

`schema.yml` is generated by `drf-spectacular` and is the contract the Nuxt
storefront's types are built from. Interactive docs are served at
`/api/v1/schema/swagger-ui` and `/api/v1/schema/redoc`. After changing any
serializer here, regenerate (`manage.py spectacular`) and re-run
`pnpm openapi-ts` + `pnpm sync:schema` in the storefront.
