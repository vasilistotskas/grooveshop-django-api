# Meilisearch index settings

Read this before you filter, sort or facet on a new field, or change a `MeiliMeta`.

Each store owns four indexes: `{schema}__ProductTranslation`, `{schema}__BlogPostTranslation`,
`{schema}__BuilderPageText` and `{schema}__ContentPageTranslation`.

| Step | Where |
|---|---|
| The settings are declared | Each model's `MeiliMeta` (`src/product/models/translation.py`, `src/blog/models/post.py`, `src/builder/models.py`, `src/page_config/models.py`) |
| Turned into a payload | `MeiliIndexSettings` (`src/meili/dataclasses.py`) and `Client.with_settings` (`src/meili/_client.py`) |
| Sent whole, with PATCH | `IndexMixin.update_meili_settings` (`src/meili/models.py`) |
| Applied on every deploy | `meilisearch_apply_settings --all-tenants`, run by the PreSync hook |

**Tell the engine only what a query really does**, because it builds a structure for each thing it may do.
When a view starts to filter, sort or facet on a field, add the field to `MeiliMeta` in the same change. The
queries are in `src/search/views/`.

## Filterable attributes

`filterable_fields` names every field a query filters or facets on. `range_fields` names the subset that is
also compared, and must be a subset of it (`filterable_attributes_payload` raises otherwise). The payload uses
the granular form of `filterableAttributes`
([Meilisearch](https://www.meilisearch.com/docs/capabilities/filtering_sorting_faceting/how_to/configure_granular_filters)):
one entry for the range fields (equality and comparison) and one for the rest (equality only).

| Index | Equality only | Equality and comparison |
|---|---|---|
| Product | `language_code`, `category`, `brand`, `attribute_values`, `active`, `is_deleted`, `in_stock`, `on_offer` | `effective_price`, `likes_count`, `view_count` |
| Blog | `language_code`, `is_published` | none |
| Builder page text, content page | `language_code` | none |

The payload also always lists the primary key (`pk`), equality only, because deleting documents filters on it.

| Product field | Why it is filterable |
|---|---|
| `active`, `is_deleted`, `language_code` | Scope every product query (`_visible_products`) |
| `category`, `brand`, `attribute_values` | The sidebar filters and their facet counts |
| `in_stock`, `on_offer` | The two checkboxes |
| `effective_price`, `likes_count`, `view_count` | The minimums and maximums, and the `facetStats` slider bounds |

Other fields (the product's `name`, `category_name`, `stock`, `discount_percent`, `master_id`, `attributes`; the
blog's `title`, `likes_count`, `category`, `category_name`, `master_id`) are in the documents and come back in
results, but the engine rejects a filter on them until they are added to `filterable_fields`.

## Searchable attributes and typo tolerance

The product index searches in this order, and the `attribute` ranking rule prefers a match in an earlier
field: `sku`, `gtin`, `mpn`, `name`, `brand_name`, `category_name`, `description`, attribute names, attribute
values.

- A code sits first, because a shopper who types one means that product.
- `brand_name` and `category_name` sit above the description, because a department title is a stronger signal
  than the same word in prose.
- Each text field except the codes carries its Greeklish shadows ([greeklish.md](greeklish.md)).
  `description` has no `_variants` bag, which exists only for short fields.
- `typoTolerance.disableOnAttributes` is `sku`, `gtin`, `mpn`: a code matches exactly or not at all, so a
  barcode one digit off finds nothing instead of another product.
- `disableOnNumbers` stays off, because it would also stop typo matching of numbers inside names.

The brand name is not translated (`Brand.name`); the category name is read in the document's language.
Renaming a brand, category, attribute or attribute value queues a reindex of its products
(`product.signals._watch_search_text`, then `product.tasks.reindex_products_for_search_text`). So does deleting
a translation, a brand or a category with its child categories.

A release that adds a searchable field reaches every index through `meilisearch_apply_settings`. Documents of
existing products gain the field at the next reindex: the nightly full sync, or
`meilisearch_sync_index product.ProductTranslation --all-tenants` at once.

## Facet search

`facet_search` is `False` on every index. It is sent twice: as the index-wide `facetSearch` setting and inside
every granular entry. No code calls the facet-search endpoint, and its database costs indexing time and disk
for every facet value. Turn it on in the model that starts to call the endpoint.

## Sortable attributes

| Index | Sortable |
|---|---|
| Product | `likes_count`, `effective_price`, `view_count`, `created_at` (the four `sort` values of product search) |
| Blog | `likes_count`, `view_count`, `created_at` |

`discount_percent` and `stock` are not sortable. `discount_percent` ranks through the custom ranking rule
`discount_percent:desc`, which needs no sortable entry.

## Faceting, pagination and cutoff

| Setting | Product | Blog | Why |
|---|---|---|---|
| `faceting.maxValuesPerFacet` | 500 | 100 | See below |
| `pagination.maxTotalHits` | 20000 | 20000 | Past about 20000 a query can take seconds ([Meilisearch](https://www.meilisearch.com/docs/capabilities/full_text_search/how_to/paginate_search_results)) |
| `searchCutoffMs` | 1500 | 1500 | How long a query may run before the engine returns what it has |

The builder and content page indexes set only the cutoff (1500) and typo tolerance.

- **Do not lower the product cap of 500.** `attribute_values` holds the value ids of every attribute in one
  facet, returned in lexicographic order and cut at the cap, so a low cap drops ids silently.
- A total above `maxTotalHits` is reported as the cap, so `estimatedTotalHits` stops at 20000.

## What a settings change costs on deploy

| Changed | Effect on each store's index |
|---|---|
| `filterableAttributes` (any entry) or `sortableAttributes` | The engine reindexes the documents. The settings task stays enqueued until done |
| `facetSearch`, `faceting`, `pagination`, `searchCutoffMs` | Applied at once, no reindex |

`update_meili_settings` waits for each task for `MEILISEARCH["SETTINGS_TASK_TIMEOUT_MS"]` (env
`MEILI_SETTINGS_TASK_TIMEOUT_MS`, 10 minutes), because a reindex outlasts the SDK's default of five seconds. A
task that outlasts it fails the command for that store (exit 1), and the engine finishes it anyway.

## Substring filter (`CONTAINS`)

`IndexQuerySet` offers a `__contains` lookup, which becomes Meilisearch's experimental `CONTAINS` filter. No code
in the project uses it. To use it:

1. Enable the feature on the server: `uv run python manage.py meilisearch_enable_experimental --feature containsFilter`.
2. Add the field to `filterable_fields` and apply the settings (`meilisearch_apply_settings --all-tenants`).
   Without this the engine rejects the filter: no free-text field is filterable.

```python
ProductTranslation.meilisearch.filter(
    name__contains="laptop", language_code="en"
)
# name CONTAINS "laptop"
```

- The value is quoted and escaped. A non-string value raises `TypeError`; the field's type is not checked.
- `CONTAINS` can be slow on a large index, so combine it with narrowing filters. For general text use
  `search()`.
- Tests: `tests/unit/meili/test_contains_operator.py`.
- [Filter expression
  syntax](https://www.meilisearch.com/docs/capabilities/filtering_sorting_faceting/advanced/filter_expression_syntax).

## Inspect an index

`meilisearch_inspect_index` prints each granular filter entry with its operators, the sortable fields,
`facetSearch`, `maxValuesPerFacet` and `maxTotalHits`. `--show-settings` prints the raw settings.

## Tests

- `tests/unit/meili/test_granular_filterable.py`: the payload builder, the models' exact settings, and that
  every filterable and sortable field is still a field of the document.
- `tests/integration/search/test_index_settings_live.py`: the live engine reports what was sent, and applying
  twice changes nothing.
