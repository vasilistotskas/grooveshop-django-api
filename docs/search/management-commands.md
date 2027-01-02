# Meilisearch management commands

The commands in `src/meili/management/commands/`, and how documents reach an index between deploys. Read this
before you sync, clear or change an index.

Run them from the repository root as `uv run python manage.py <command>`. `<command> --help` lists every
option.

## Which stores a command reaches

Every command except `meilisearch_enable_experimental` takes `--tenant <schema>` or `--all-tenants`
(`core.management.tenant_mixin`). Without either it runs against the schema of the current connection: the
public schema, which holds no store's products.

`--all-tenants` reaches the active stores only, because these commands call Meilisearch for each store. A
suspended store's indexes miss the deploys' settings and the daily sync. So reactivating it
(`activate_tenant`) queues `sync_meilisearch_indexes` (`src/meili/tasks.py`), which applies each index's
settings and then its documents.

Index names are prefixed per store, `{schema}__*` (`IndexMixin.get_meili_index_name()`).

## The commands

| Command | What it does |
|---|---|
| `meilisearch_sync_index <app>.<Model>` | Syncs one model's documents (upsert only) |
| `meilisearch_sync_all_indexes` | Syncs every indexed model, then removes documents that are no longer in the database |
| `meilisearch_apply_settings` | Re-applies every model's `MeiliMeta` settings, without sending documents |
| `meilisearch_inspect_index` | Prints settings and statistics |
| `meilisearch_drop` | Clears the schema's indexes and data |
| `meilisearch_update_index_settings` | Changes pagination, cutoff or faceting of one index |
| `meilisearch_update_ranking` | Replaces the ranking rules of one index |
| `meilisearch_enable_experimental` | Turns an experimental server feature on or off |

### `meilisearch_sync_index <app>.<Model>`

For example `product.ProductTranslation` or `blog.BlogPostTranslation`. Option: `--batch_size N`. A release
that adds a field to the index document needs this with `--all-tenants` after the deploy, so documents
indexed earlier gain the field.

### `meilisearch_sync_all_indexes`

| Option | Effect |
|---|---|
| `--batch_size N` | Documents per import batch (default 1000) |
| `--app LABEL` | Only the models of one app |
| `--exclude app.Model [...]` | Skip these models |

### `meilisearch_apply_settings`

Re-applies filterable, searchable and sortable attributes, ranking rules, synonyms, typo tolerance, facet
search, faceting and pagination. The PreSync hook runs it with `--all-tenants` on every deploy. It tries every
store and exits non-zero if any failed. `--index <ModelName>` limits it to one model (`ProductTranslation`,
`BuilderPageText`). [Index settings](index-settings.md) says what is applied and why.

### `meilisearch_inspect_index`

Options: `--index {product,blog}`, `--show-synonyms`, `--show-settings`.

### `meilisearch_drop`

The public schema owns the unprefixed index names. Options: `--recreate` (create the indexes again) and
`--force` (skip the confirmation).

### `meilisearch_update_index_settings`

Uses the dedicated endpoints, so the rest of the index settings stay.

| Option | Sets |
|---|---|
| `--index {ProductTranslation,BlogPostTranslation}` | Required |
| `--max-total-hits N` | `maxTotalHits` |
| `--search-cutoff-ms N` | `searchCutoffMs` |
| `--max-values-per-facet N` | `maxValuesPerFacet` |

### `meilisearch_update_ranking`

Options: `--index {ProductTranslation,BlogPostTranslation}` and `--rules "words,typo,..."`, both required. It
checks only that each rule is a built-in one or `<field>:asc|desc`. **The change does not last:** the next
deploy's `meilisearch_apply_settings` restores `MeiliMeta.ranking_rules`, so put a permanent change there.

### `meilisearch_enable_experimental`

`--feature {containsFilter,vectorStore,editDocumentsByFunction}` (required), `--disable`.

## First-time setup

```bash
uv run python manage.py meilisearch_sync_all_indexes --all-tenants
uv run python manage.py meilisearch_apply_settings --all-tenants
```

## Timeouts

- A wait for a settings task: `MEILISEARCH["SETTINGS_TASK_TIMEOUT_MS"]` (`MEILI_SETTINGS_TASK_TIMEOUT_MS`, 10
  minutes), because changing a filterable or sortable attribute rebuilds the index.
- Every other wait (document additions of the sync commands, clears, drops):
  `MEILISEARCH["TASK_TIMEOUT_MS"]` (`MEILI_TASK_TIMEOUT_MS`, 5 minutes) unless the caller names a time.
- The one-document index and remove tasks wait a short fixed time on purpose: a timeout there is retried with
  backoff, which frees the worker.

## How documents reach an index

A save of one product queues one `meili.index_document` task. Anything that changes many products at once
goes through `meili.batching.queue_documents`, which queues `meili.index_documents` tasks of
`INDEX_TASK_BATCH_SIZE` (500) documents on commit. For products, call `product.signals.reindex_products_by_pk`:
bulk activate, the price sweeps, `offer_sync`, a brand or category delete and the search-text reindex all use
it.

A batch task:

1. Loads the rows with the model's `get_meilisearch_queryset()`.
2. Adds those that pass `meili_filter()` in one `add_documents` call.
3. Removes the others in one delete by filter (`Client.delete_documents_by_primary_key`).

Both calls are attempted whatever the first does, so one bad document cannot leave deactivated products
searchable. The first failure is raised afterwards, so the retry rules cover the whole batch. A pk with no
row is skipped. A timeout is retried with backoff (`SEARCH_TRANSIENT_ERRORS`); a task the engine marks
`failed` is not.

A writer that saves many rows wraps them in `meili.batching.collect_reindex()`. Inside it, the product,
product-attribute and generic `IndexMixin` save signals hand their documents to the collector, and the block
queues the deduplicated set once on exit, also when it raises. A nested block joins the outer one. Each
document is queued in the schema it was saved in. The synchronous DEBUG path is not collected.

## Deleting documents

**Always delete by filter on the primary key** (`POST /documents/delete`, `<primary key> IN ["a", "b"]`, built
by `meili.filters.primary_key_filter`), never `delete_documents(ids)`, which the SDK deprecates.

- A filter needs a filterable attribute, so the payload always lists the model's primary key (`pk`).
- The settings reach the engine before any pod of a release rolls, because the PreSync hook applies them
  first.
- That hook step reports a failure and goes on. If it failed, a filter delete fails naming the attribute
  until you run `meilisearch_apply_settings`.
- Ids are not chunked: the engine's payload limit (100 MB by default) is the only documented bound.

## A new task name during a rollout

A release that adds a task to the `meilisearch` queue (`meili.*` in `CELERY_TASK_ROUTES`) has a window while it
rolls. A new web pod can publish the name while an old worker is still running, and the old worker drops the
message as unregistered, so those documents stay as they were.

The daily `sync-meilisearch-indexes` beat entry (02:00) heals it. To close the window at once, run
`meilisearch_sync_all_indexes --all-tenants` after the rollout. `meilisearch_sync_index` only upserts, so it
would leave a document that should have been removed.
