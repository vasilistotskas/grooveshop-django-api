# Product search facets: counts and ranges

`GET /api/v1/search/product` (`product_meili_search`, `src/search/views/product.py`) can answer a whole filter
sidebar in one request. Read this before you change how a facet is counted.

The `facets` parameter names the facets to return: `category`, `brand`, `attribute_values`, `effective_price`,
`likes_count`, `view_count`, `language_code` and `price_range` (no index holds a `price_range` field). Any other
name is ignored. The response carries `facetDistribution` (counts per key) and `facetStats` (`min` and `max` of
a numeric facet).

Without `sidebarFacets`, each facet covers the request's own matches: the query and every filter narrow it.
The exception is `attribute_values`, which is always counted the sidebar way.

## Disjunctive counts

A sidebar that narrowed its own counts would hide the alternatives to a pick: tick one brand and every other
brand shows 0. So a filter's own values are counted **without that filter's clause**, while every other filter
still narrows them. Meilisearch has no single-request option for this. Its recipe is a `multi-search` with the
main query and one count-only query per filter.

`src/meili/querysets.py` does this for a `FacetGroup`:

- `filter_facet_group(facet, selected, members)` adds the `facet IN [...]` clause and records the group.
- When the facet is also in `set_facets`, `search()` sends the group's count query: `limit` 0, only that
  facet, and the same `q`, matching strategy and locales.
- `members` lists every facet key the group governs. Only its **unselected** members are read from the count
  query. A selected key keeps the main query's count, which already is its count without its own clause.
- `members=None` makes the group the whole facet field, so the result equals a request without that clause.
  The `category` and `brand` filters are groups of this kind.

`attribute_values` always uses groups, one per attribute (`src/product/attribute_selection.py`). `category` and
`brand` do only with `sidebarFacets=true`.

Without a selection, or without `attribute_values` in `facets`, the request is a single query. With a
selection it is `1 + N` queries in one round trip, `N` being the attributes with a selection.

## The facet value cap

A facet returns at most `maxValuesPerFacet` values (500 for products), in ascending alphanumeric order of the
key unless `sortFacetValuesBy` says otherwise. `attribute_values` holds every attribute's values in one facet, so
a catalogue with more than 500
distinct values loses the rest from `facetDistribution`.

The count queries match more documents than the main query, so they can hit the cap where the main query
does not. That is why a selected value is counted by the main query and stays listed; only a sibling can fall
past the cap.

## `sidebarFacets`

`sidebarFacets=true`, with `scopeCategory` optionally, turns the requested facets into the sidebar's:

| Facet | Counted over |
|---|---|
| `category` | The query and every filter except `categories` (the scope category's own clause included) |
| `brand` | The query and every filter except `brands` |
| `attribute_values` | The query and every filter except that attribute's own values |
| `effective_price` stats | The active products of the language in `scopeCategory`'s subtree, or all of them; no query, no filter |
| `likes_count`, `view_count` stats | The active products of the language; no query, no filter, no scope |

`categories` stays a filter of the listing: the page's category and the shopper's picks together.
`scopeCategory` only scopes the price range, so the slider keeps the category's own bounds while filters
change.

The three ranges are `StatsBaseline`s (`IndexQuerySet.stats_over`): extra queries of the same `multi-search`
with an empty `q` and only the baseline's filters. Those facets leave the main query, so the response carries
no filtered stats or distributions for them.

The zero-result retry re-runs the whole `multi-search`, so the counts describe the query the listing shows.
The engine settings behind this (which fields filter, which compare, the cap) are in
[index settings](index-settings.md).

`tests/integration/search/test_product_search_sidebar_facets.py` checks each count against a request made for
that facet alone, on a live engine, for every filter combination in `COMBINATIONS` and in two scopes.

## Facet reads are not searches

A request that asks for facets and at most one product (`COUNT_ONLY_MAX_LIMIT`, `src/search/analytics.py`) is
a facet read: the shopper sees nothing to click. `mark_count_only` flags it, and
`SearchAnalyticsMiddleware` records no `SearchQuery` for it. A request for results, with or without facets,
is a search.
