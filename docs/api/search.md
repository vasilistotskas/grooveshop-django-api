# Search API

Search over products and blog posts with Meilisearch, plus click attribution, trending queries and per-store
analytics. Read this when you call these endpoints or change `src/search/`.

| File | What it does |
|---|---|
| `src/search/views/` | The five endpoints |
| `src/search/params.py` | Parameter parsing, sort and facet allowlists, the zero-result retry |
| `src/search/serializers.py` | The response shapes |
| `src/search/middleware.py`, `analytics.py` | What is recorded for analytics |
| `src/meili/querysets.py` | The queries sent to Meilisearch |

`schema.yml` is the contract the storefront's types are built from. Interactive docs are at
`/api/v1/schema/swagger-ui` and `/api/v1/schema/redoc`. After you change a serializer here, regenerate the schema
(`manage.py spectacular`), then run `pnpm openapi-ts` and `pnpm sync:schema` in the storefront.

## Conventions

- The base URL is `/api/v1` on the store's own API host. Never hardcode a store's domain.
- Response bodies are camelCase (`CamelCaseJSONRenderer`). A leading underscore is mangled by the renderer, so
  Meilisearch's `_formatted`, `_rankingScore` and `_matchesPosition` are served as `formatted`, `rankingScore`
  and `matchesPosition`.
- Query parameters accept either spelling (`languageCode` or `language_code`). The schema advertises camelCase.
- Languages are `el` (default) and `en`.

## Endpoints

| Endpoint | Method | Who may call |
|---|---|---|
| `/api/v1/search/product` | GET | Anyone; `404` when the store has the catalogue off |
| `/api/v1/search/blog/post` | GET | Anyone; `404` when the store has the blog off |
| `/api/v1/search/click` | POST | Anyone |
| `/api/v1/search/trending` | GET | Anyone; `contentType=product` is `404` when the catalogue is off |
| `/api/v1/search/analytics` | GET | Store staff (`IsStoreStaff`) |

Analytics is for store staff, not only platform superusers: the data is per store, and `is_superuser` read on a
store host comes off a store-schema row (`is_platform_superuser`).

## Product search

`GET /api/v1/search/product`

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `query` | string | `""` | The words |
| `languageCode` | string | none | Only documents of this language |
| `limit` | integer | 20 | Capped by the store setting `SEARCH_MAX_LIMIT` (100) |
| `offset` | integer | 0 | |
| `categories` | comma-separated ids | none | Each id stands for its whole subtree |
| `brands` | comma-separated ids | none | |
| `attributeValues` | comma-separated ids | none | See below |
| `inStock` | boolean | none | Only products with stock above zero |
| `onOffer` | boolean | none | Only products [on offer](#on-offer) |
| `priceMin`, `priceMax` | number | none | On `effective_price` |
| `likesMin`, `viewsMin` | integer | none | |
| `sort` | string | none | `effectivePrice`, `likesCount`, `viewCount` or `createdAt`, with a leading `-` for descending. Others are ignored |
| `facets` | comma-separated | none | [Facets](../search/facets.md) |
| `sidebarFacets`, `scopeCategory` | boolean, id | none | [Sidebar facets](../search/facets.md#sidebarfacets) |

- The three id lists take at most 100 distinct ids each (`MAX_INT_CSV_ITEMS`, `src/core/api/query_params.py`). A
  repeated id counts once, and more is a `400` `too_many_values`.
- `inStock` and `onOffer` take `true`, `false`, `1` or `0`; `false` is the same as absent, anything else a `400`.

The response is `queryId`, `relaxedQuery`, `limit`, `offset`, `estimatedTotalHits` and `results`, plus
`facetDistribution` and `facetStats` when `facets` was requested. Hits carry the card fields `brandName`,
`reviewCount` (approved reviews only), `createdAt` and `lowStockThreshold`, read from the database like
`categoryName`, so they are never stale.

`brand`, `in_stock`, `discount_percent` and `on_offer` are indexed. After a release that adds an indexed field,
run `meilisearch_sync_all_indexes --all-tenants --app product`, which applies the new filterable attribute and
sends every document again.

### Attribute filters

`attributeValues` is one flat list of attribute value ids. `AttributeSelection`
(`src/product/attribute_selection.py`) groups the ids by the attribute each belongs to:

- values of **one attribute are alternatives** (OR);
- **every attribute with a selection narrows** the result (AND).

With colour values 10 and 11 and a length value 20, `attributeValues=10,11,20` means
`(Colour 10 OR 11) AND Length 20`.

The product list's `attributeValue_In` filter (`src/product/filters/product.py`) uses the same class, so the two
cannot drift. The agent gateway's catalogue search never sends `attributeValues`. An id that belongs to no
attribute (a deleted value in an old link) is a group that matches no product, so the request lists nothing
instead of losing the filter.

With `facets=attribute_values`, an attribute's own selection does not shrink its own counts, while the other
attributes' selections do. [Facets](../search/facets.md) explains how, and the cap of 500 values per facet.

The other facets follow every filter, their own included. A caller that wants a facet's counts without its
own selection leaves that parameter off the facet request, or uses `sidebarFacets`.

## On offer

`src/promotion/offers.py` is the one definition of "on offer", for the search index, the product feed and page
API and the search cards, so the `onOffer` filter and the badge agree. Search hits, `/product/feed` and the
product page carry `offerKind` (`"MARKDOWN"`, `"PROMOTION"` or `null`, optional in the schema). The product list
does not.

| `offerKind` | When |
|---|---|
| `MARKDOWN` | `discountPercent > 0`. It wins over a promotion, so the storefront can show the "-20%" |
| `PROMOTION` | A live promotion covers the product (below) |
| `null` | Otherwise |

A promotion counts when all of these hold (`publicly_listable`, the filter of the `/offers` page):

- `trigger` is `AUTOMATIC`, never a coupon code;
- `targetScope` is `PRODUCTS` or `CATEGORIES` (a category includes its subtree);
- the benefit is `PERCENTAGE`, `FIXED_AMOUNT`, `BXGY` or `FREE_GIFT`;
- it is active, inside its window and below `usageLimitTotal`;
- the product is not in `excludedProducts` or `excludedCategories`.

Not counted: `FREE_SHIPPING`, `ORDER`-scope promotions, the gift side of `BXGY` and `FREE_GIFT`, and every
promotion while `PROMOTIONS_ENABLED` is off. `excludeDiscountedProducts` needs no clause: it only drops products
with a markdown, which are already `MARKDOWN`.

The kind is a SQL expression (`offer_kind_expression`), annotated by `Product.with_offer_kind()` for the API
and by the bulk indexing queryset, so it costs no query per row. Products nested in cart, order or favourite
lines carry `offerKind: null`, because those are not badge surfaces.

### Keeping `on_offer` fresh

A promotion can change a product's status without the product being saved, so
`src/promotion/offer_sync.py` reindexes the affected products:

- `src/promotion/signals.py` marks a promotion when it is saved or deleted, its products, categories or
  exclusions change, or its total usage limit is reached or freed. Publishing or withdrawing a code marks it
  too, for the price record only: only a product whose page shows another price is reindexed.
- Marks are coalesced in the cache per store, and one `reindex_offer_products_task` runs 15 seconds after the
  first. Removed members are captured before the change.
- A category moved or deleted marks the products of its branch when a promotion names or leaves out a
  category.
- `reindex_offer_window_changes_task` (every 5 minutes, fanned out by `fanout_reindex_offer_window_changes`)
  reindexes the products of promotions whose
  `starts_at` or `ends_at` passed since its last run. Its cursor is a `core.SweepCursor` row and moves only
  after the reindex was dispatched. A store's first run looks back one day.
- Switching `PROMOTIONS_ENABLED` or the plan's `promotions_enabled` queues the store's whole price sweep.

## Blog post search

`GET /api/v1/search/blog/post`

| Parameter | Type | Default |
|---|---|---|
| `query` | string, required | |
| `languageCode` | string | all languages |
| `limit` | integer | 10, capped by `SEARCH_MAX_LIMIT` |
| `offset` | integer | 0 |

Only published posts. There are no category or date parameters.

## Search click

`POST /api/v1/search/click` answers `202` with `{"detail": "Accepted."}`. The click is saved by a task, and a
broker outage drops it.

| Field | Type | Meaning |
|---|---|---|
| `queryId` | UUID | The `queryId` of the search response |
| `resultId` | string | Product or blog post id |
| `resultType` | string | `product` or `blog_post` |
| `position` | integer | Position in the results, from 0 |

## Trending searches

`GET /api/v1/search/trending`

| Parameter | Type | Default |
|---|---|---|
| `languageCode` | string | all |
| `contentType` | string | `product` |
| `limit` | integer | 8, between 1 and 20 |

The most popular queries of the last 24 hours that found results, cached 5 minutes per
`(languageCode, contentType, limit)`.

```json
{
  "windowHours": 24,
  "contentType": "product",
  "languageCode": null,
  "results": [{ "query": "laptop", "count": 152 }]
}
```

## Search analytics

`GET /api/v1/search/analytics`, store staff only.

| Parameter | Type | Default |
|---|---|---|
| `startDate` | `YYYY-MM-DD` | all history |
| `endDate` | `YYYY-MM-DD` | now |
| `contentType` | `product`, `blog_post` or `federated` | all |

- Both dates are whole days in the server's `TIME_ZONE` (Europe/Athens by default), and both are included.
- A date that is not `YYYY-MM-DD`, or a `startDate` after `endDate`, is a `400`.
- `federated` only matches rows that an older endpoint recorded.

It returns `dateRange`, `topQueries` (the top 20, with `count`, `avgResults`, `clickThroughRate`),
`zeroResultQueries`, `searchVolume` (`total`, `byContentType`, `byLanguage`), `performance` and an overall
`clickThroughRate`.

`performance.avgProcessingTimeMs` is Meilisearch's engine time, in whole milliseconds, averaged over the rows.
It is not request latency. A retried query's row holds both passes. A row with no timing is left out, and a
range with only such rows reports `0.0`. No search response carries the timing.

## Behaviour to know

- **Greeklish** is handled at index time, so queries reach Meilisearch unchanged. Do not expand queries on the
  client. See [Greeklish](../search/greeklish.md).
- **Search cutoff.** Each index sets `searchCutoffMs` to 1500. The response carries no timeout flag, so a
  cut-off search looks like a complete one.

## Errors

A bad request is a `400` with the field-keyed body of every API error, camelCased, with `code` and `fields`
([error contract](../error-contract.md)):

```json
{
  "limit": "Must be a valid integer.",
  "code": "invalid_integer",
  "fields": {"limit": [{"message": "Must be a valid integer.", "code": "invalid_integer"}]}
}
```

`limit` and `offset` are whole numbers from 0 to 2^63 - 1 (`core.utils.ids.MAX_ID`). Meilisearch accepts any
unsigned 64-bit value and clamps it to `maxTotalHits`, so a larger number, or a non-integer, is this `400` and
the engine is not called (`tests/integration/search/test_search_numbers_live.py`).

## Rate limits

| Scope | Endpoints | Rate |
|---|---|---|
| `search` (`SearchThrottle`) | product, blog, trending | 120 a minute |
| `search_click` (`SearchClickThrottle`) | click | 60 a minute, its own budget so clicks cannot starve searches |

Both count per user or IP (`src/search/throttles.py`), and the global daily `anon` and `user` limits apply on
top. Analytics has only the global limits. Rates live in `settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]`
and are off when `DEBUG`. A refusal is a `429` with `Retry-After`, and no `X-RateLimit-*` headers.
