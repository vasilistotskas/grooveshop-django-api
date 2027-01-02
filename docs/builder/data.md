# Page builder: data on a page, and what purges it

A block can show records of the store, such as a product or a list of posts. Read this before
changing what a data setting may hold, or which pages are purged when a record changes.

| File | What it does |
|---|---|
| `src/builder/data_sources.py` | Checks a data setting and says what it names and depends on |
| `src/builder/data_purge.py` | Finds the pages a changed record reaches and purges them |

The code wins over this page.

## Data settings

A block declares a data setting in the catalogue's `data` map, next to `refs`:

| Declaration | The setting holds |
|---|---|
| `{field: "ref", kind, onMissing}` | The id of one record (a slug for a page), checked like a `refs` entry |
| `{field: "query", source, onEmpty, maxLimit}` | A list: hand-picked (`{mode: "picked", ids}`) or a rule |

`source` is one of `product`, `blogPost`, `category`, `blogCategory` or `promotion`, and each takes its
own rules:

| Source | Rule keys |
|---|---|
| `product` | `mode: "filter"`, `categories`, `ordering`, `stock`, `limit` |
| `blogPost` | `mode: "filter"`, `category`, `featured`, `ordering`, `limit` |
| `category` | `mode: "roots"` or `"children"` (with `parent`), and `limit` |
| `blogCategory`, `promotion` | `limit` only |

- Product `ordering` is `newest`, `mostViewed`, `mostLiked`, `topRated`, `discounted`, `priceAsc` or
  `priceDesc`. Blog post `ordering` is `newest` or `mostViewed`.
- `stock` is optional. Without it stock is ignored. `inStockFirst` puts products in stock before
  sold-out ones, each group in the chosen ordering. `inStockOnly` leaves sold-out products out.
  Any other value, `any` included, is `invalid_data_value`.
- A hand-picked list takes `mode` and `ids` only, so `stock` there is `unknown_filter`.

`data_sources.check(declaration, value)` judges a value and says what it names. An invalid value
yields problems and nothing else:

| Code | Problem |
|---|---|
| `invalid_data_value` | The value is not valid |
| `unknown_filter` | A key the list does not have |
| `too_many_ids` | More ids than a list may name |
| `too_many_queries` | The document asks for more lists than `dataLimits.maxQueriesPerDocument` |

Each problem points at the offending key. The limits (`maxPickedIds`, `maxFilterIds`,
`maxQueriesPerDocument`, `maxQueryLimit`) live in the catalogue only, and one that declares `data`
without `dataLimits` is refused. `tests/fixtures/builder/data-cases.json`, copied from the storefront,
holds both sides to one vocabulary. `tests/unit/builder/test_data_sources.py` runs every case.

### The index rows

A valid value yields rows in `BuilderVersion.refs` and, for the current release, `BuilderReference`:

- **Records it names** (`product`, `category`, `blogCategory`, `blogPost`, `topic`, `promotion`). Publish
  checks that they exist, and "used on N pages" lists them.
- **Lists it asks for**, as a query kind (`queryProduct`, `queryBlogPost`, `queryCategory`,
  `queryBlogCategory`, `queryPromotion`). The `target` is a facet: `*` for an unbounded list, or
  `category:<id>` or `parent:<id>`.

There is one row per facet, and a change matches any of them. That can purge too much and never too
little. A facet is not a record, so nothing checks that it exists.

## When a record changes

The storefront caches rendered pages, so a changed record must purge the pages that show it.
`documents_for` looks up the current release's documents that name the record, or ask for a list it
can enter or leave. A product's facets include its categories **with their ancestors**, in both the old
and new value.

1. Receivers on `Product`, `ProductCategory`, `BlogPost`, `BlogCategory`, `Promotion`, their translations
   and `PromotionCode` work out the affected documents when the transaction commits.
2. They queue the document keys in a per-store Redis set.
3. The batched purge (`core.cache.invalidation`) sends them as `builderDocuments`, at most 64 per call
   with empty `patterns`, through the `builder_documents` surface.
4. The storefront maps each key to its own routes.

Rules:

- **Purge too much rather than too little.** A list is matched by any of its facets.
- Surfaces that purge documents run last in a batch. A page rendered in between must not cache the data
  that is about to be purged.
- A deleted record's id is read before the commit, because Django clears it when the delete returns
  and the admin commits later.
- A write that sends no `post_save`, such as a queryset `update()` of stock, calls
  `data_purge.record_products`. The demo reset does
  (`src/devtools/demo_account/reset.py: _refresh_restocked`).
- A blog post dated in the future is purged when its date arrives (`core.publication`), with no save.

### Stock

A save of `stock` or `updated_at` alone queues nothing, **unless** it sells the product out or brings it
back (`product.availability`). A list that puts products in stock first or hides sold-out ones then
shows something else. The index keeps a list's facets and not its `stock` rule, so the flip reaches
every list that a product edit reaches.

The same definition of a significant stock save purges the `products` and `sitemap_seo` cache surfaces
(`core.cache.invalidation.register_significant_save`), which hold the data the pages are rebuilt from.
A `pre_save` of the product reads the stored category and stock in one query, so a sale costs no query
for either purge.

### Promotions and codes

- A promotion reaches the pages that name it, the offer lists and every page that shows a product,
  because it changes discount badges and prices.
- So does a promotion that enters or leaves what shoppers see with no save: its window opens or
  closes, or its total or code usage limit is reached or freed
  (`promotion.offer_sync.listing_changed`).
- A canceled unpaid order gives its use back. It reaches a page only if the limit had been reached
  (`promotion.signals._had_reached`), because below the limit nothing was hidden and such orders are
  ordinary traffic.
- A coupon code changes no price. It reaches only the pages that name its offer and the offer lists,
  looked up once per transaction.
