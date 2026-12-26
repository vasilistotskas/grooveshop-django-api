# Page builder: data on a page, and what purges it

## Typed data props (`src/builder/data_sources.py`)

A block can declare a setting in the catalogue's `data` map, beside `refs`:

- `{field: "ref", kind, onMissing}`: the setting holds one record's id (a slug
  for a page), checked like a `refs` entry;
- `{field: "query", source, onEmpty, maxLimit}`: the setting holds a descriptor,
  a hand-picked list (`{mode: "picked", ids}`) or a rule
  (`{mode: "filter", ...}`, `{mode: "roots" | "children", ...}`, `{limit}`),
  for `source` in `product`, `blogPost`, `category`, `blogCategory`,
  `promotion`.

A product rule (`{mode: "filter", ...}`) takes `categories`, `ordering`
(`newest`, `mostViewed`, `mostLiked`, `topRated`, `discounted`, `priceAsc`,
`priceDesc`), `limit` and an optional `stock`: `any` (or no key) ignores
stock, `inStockFirst` puts products in stock before sold-out ones (each group
in the chosen ordering), `inStockOnly` leaves sold-out products out. Any other
value is `invalid_data_value`; a hand-picked list takes no `stock`
(`unknown_filter`). Stock does not change the facets of the list (see the
purge section below).

`data_sources.check(declaration, value)` judges a value and says what it
names. A value that is not valid yields problems and nothing else:
`invalid_data_value`, `unknown_filter` (a key the list does not have) and
`too_many_ids`, each at the pointer of the offending key; a document that
asks for more lists than the catalogue's `dataLimits.maxQueriesPerDocument`
gets `too_many_queries`. The caps (`maxPickedIds`, `maxFilterIds`,
`maxQueriesPerDocument`, `maxQueryLimit`) live in the catalogue only; a
catalogue that declares `data` without `dataLimits` is refused as unexpected.
The vocabulary is held equal to the storefront's by
`tests/fixtures/builder/data-cases.json`, copied and pinned like the other
sources (`tests/unit/builder/test_data_sources.py` runs every case).

A valid value yields two kinds of index row, both in `BuilderVersion.refs` and,
for the current release, `BuilderReference`:

- the records it names (`product`, `category`, `blogCategory`, `blogPost`,
  `topic`, `promotion`): existence-checked at publish and listed by "used on N
  pages";
- the lists it asks for, as a query kind (`queryProduct`, `queryBlogPost`,
  `queryCategory`, `queryBlogCategory`, `queryPromotion`) whose `target` is a
  facet: `*` when no filter bounds the list, `category:<id>` or `parent:<id>`
  when one does. One row per facet: a change matches any of them, which can
  over-purge and never under-purge. A facet is not a record, so it is never
  existence-checked.


## A changed record reaches the pages that show it (`src/builder/data_purge.py`)

The storefront caches a rendered page, so a product, category, post or
promotion that changes must purge the pages that show it. The index above
answers which: `documents_for` looks up the documents of the current release
that name the record (a `product` row) or ask for a list it can enter or leave
(a `queryProduct` row whose facet is `*` or one of the record's categories,
WITH its ancestors, in its old and its new value).

Receivers on `Product`, `ProductCategory`, `BlogPost`, `BlogCategory`,
`Promotion`, their translations and `PromotionCode` compute the affected documents when the
transaction commits and queue them in a per-store Redis set; the batched purge
(`core.cache.invalidation`) then sends the storefront `builderDocuments`
(document keys, at most 64 per call, `patterns` empty) through the
`builder_documents` surface, and the storefront maps a key to its own routes.
A save of `stock` or `updated_at` alone queues nothing, unless it sells the
product out or brings it back (stock crossing zero, `product.availability`): a
list that puts products in stock first or leaves sold-out ones out then shows
something else, so the save reaches the same pages a product edit does. The
index records a list's facets, not its `stock` rule, so every list is reached.
That one definition of "this stock save matters" serves both purges: the
documents here and the `products` and `sitemap_seo` cache surfaces
(`core.cache.invalidation.register_significant_save`), which are the data the
pages are rebuilt from (`builderDataProduct`), the product pages and the
listing. A `pre_save` of the product reads the stored category and stock in
one query, so a sale costs no query for either purge. In a batched purge the
surfaces that purge documents run last, so a page rendered in between never
stores the data cache that is about to go. A promotion reaches the pages that
name it, the offer lists and every page that shows a product. So does one that
enters or leaves what shoppers are told of with no save: its window opens or
closes, or its total or code usage limit is reached or freed
(`promotion.offer_sync.listing_changed`). A canceled unpaid order gives its use
back, and reaches a page only where the limit had been reached
(`promotion.signals._had_reached`): below it nothing was hidden, and such orders
are ordinary traffic. A coupon code moves no price: it reaches the pages that name
its offer and the offer lists, looked up once per transaction. A deleted record's id is read
before the commit: Django clears it from the instance when the delete returns,
and the admin's transaction commits later. A write that sends no
`post_save` (a queryset `update()` of stock, as the demo reset's restore in
`src/devtools/demo_account/reset.py: _refresh_restocked`) queues the same documents
with `data_purge.record_products`. Over-purging is safe;
under-purging is the bug, so a list is matched by ANY of its facets.
