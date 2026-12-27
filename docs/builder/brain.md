# Page builder: store brain retrieval

Read-only retrieval endpoints that give the storefront editor assistant and
`/mcp/admin` tools grounded facts from one store's catalogue, blog, published
pages, content pages and customer reviews. Source: `src/builder/models.py`
(`BuilderPageText`), `src/builder/page_text.py` (plain-text extraction),
`src/builder/storefront.py` (`pinned_catalogue`), `src/builder/brain.py`
(federated search and review summary), `src/builder/views/brain.py`,
`src/builder/management/commands/rebuild_page_text.py`,
`src/page_config/models.py` (`ContentPageTranslation`),
`src/page_config/signals.py`, `src/core/utils/redaction.py`. The code wins
over this page.

## The four indexes

Each store owns four tenant-prefixed Meilisearch indexes (`{schema}__*`),
all pinning the shared `{oneTypo: 4, twoTypos: 8}` typo tolerance and
`searchCutoffMs: 1500`:

| Kind (`ReferenceKind`) | Model | Title field | Text field | Ref `id` |
|---|---|---|---|---|
| `product` | `product.ProductTranslation` | `name` | `description` | `int(master_id)` |
| `blogPost` | `blog.BlogPostTranslation` | `title` | `body` | `int(master_id)` |
| `page` | `builder.BuilderPageText` | `title` | `body` | `name` (key after `:`) |
| `contentPage` | `page_config.ContentPageTranslation` | `title` | `body` | `slug` |

`BuilderPageText` stores the extracted plain text of each released `page:*`
and `template:*` document per served language. Extraction resolves each
document with `builder.published.resolve_document` (merging the language
overlay and dropping disabled nodes) and walks `translatable` pointers
against the pinned design catalogue (`src/builder/catalogues/*.json`, via
`builder.storefront.pinned_catalogue`), stripping HTML from `rich_text`
pointers with `core.utils.html_text.visible_text`. No live storefront HTTP
call is ever made. `body` is capped at `BUILDER_PAGE_TEXT_MAX_CHARS` (20000).

`ContentPageTranslation` inherits `IndexMixin` directly, indexing `slug`,
`title`, HTML-stripped `body` (`visible_text`) and Greeklish shadows for
live content pages (`master.is_live`).

## Freshness and first fill

- **Builder releases**: `builder.services.publishing.create_release` calls
  `page_text.rebuild(release)` right after `references.rebuild_index`: it saves
  only new or changed rows inside `meili.batching.collect_reindex()`, deletes
  removed ones, and writes the pinned catalogue's hash on the release
  (`BuilderRelease.page_text_catalogue_hash`). That single hook covers
  `publish`, `publish_version`, `rollback`, `delete_page`, `release_again`,
  scheduled publishes (`scheduling.execute`), `seed_store`,
  `seed_with_content` and `install_document`.
- **A deploy that pins another catalogue**: `manage.py after_release` (the
  Argo CD PostSync hook, `docs/migrations.md`) runs `rebuild_page_text
  --all-tenants --stale`. A page published with a new block type before
  Django's pinned catalogue knew it gets its text then, without a publish. A
  store whose current release already names the pinned hash is left alone; one
  released by an image from before the column names none and is read again.
  Suspended stores are included, a store that fails does not stop the others,
  and a failure is said in the hook's log and does not fail the deploy.
- **Content pages**: `page_config.signals` re-queues a page's translations on
  `ContentPage` `post_save` (publish, unpublish, future `published_at`, slug
  change) and on `core.publication.went_live`. Translation saves and deletes
  go through `IndexMixin` signals; deleting a `ContentPage` cascades to its
  translations and deletes their documents. Unpublished translations are
  removed when `index_document_task` / `index_documents_task` sees
  `meili_filter()` is false.
- **Settings, sync and provisioning**: `meilisearch_apply_settings` (PreSync)
  discovers every concrete `IndexMixin` model; `meilisearch_sync_all_indexes`
  and the daily 02:00 `sync_meilisearch_indexes` task discover them via the
  MRO; tenant provisioning (`_create_meili_indexes`) iterates
  `IndexMixin.__subclasses__()` and reaches both models directly.
- **By hand**, after a deploy whose step failed, and after a change to the code
  that reads the texts (`page_text.extract`, `BUILDER_PAGE_TEXT_MAX_CHARS`),
  which the catalogue's hash says nothing of:
  1. `uv run python manage.py rebuild_page_text --all-tenants` (without
     `--stale` it reads every store's pages again, and indexes what changed)
  2. `uv run python manage.py meilisearch_sync_index builder.BuilderPageText --all-tenants`
  3. `uv run python manage.py meilisearch_sync_index page_config.ContentPageTranslation --all-tenants`
  (Steps 2 and 3 can also be left to the 02:00 daily sync.)

## `GET /api/v1/builder/brain/search`

Runs one federated Meilisearch query (`client.tenant_search_client().multi_search`
with `federation={"limit": limit, "offset": 0}`) over the bound store's
indexes only. Never cached; refused with `404` in the public schema before
touching Meilisearch.

| Parameter | Rules |
|---|---|
| `q` | Required, stripped, at most 200 characters (`400 invalid_brain_search`, `param: "q"`). Shorter than `BUILDER_BRAIN_SEARCH_MIN_CHARS` (2) returns empty results without calling Meilisearch. |
| `kinds` | Optional comma-separated subset of `product`, `blogPost`, `page`, `contentPage` (duplicates collapsed; unknown value is `400 invalid_brain_search`, `param: "kinds"`). All when omitted. |
| `locale` | Optional, via `builder.localization.requested_locale`. Must be one the store serves (`Tenant.served_locales`); missing, blank, unknown or unserved falls back to the store's `default_locale`. |
| `limit` | Optional integer `1..BUILDER_BRAIN_SEARCH_MAX_LIMIT` (default 5, max 10; invalid is `400 invalid_brain_search`, `param: "limit"`). |

Response: `{kinds: [...], results: [{kind, ref: {kind, id}, title, snippet, locale, source?}]}`
(`source` is `page` or `template` on `page` hits). Snippets come from
Meilisearch `_formatted` crop when present, else the plain field, collapsed
and cut on a word boundary to `BUILDER_BRAIN_SNIPPET_CHARS` (300). Every hit
is checked with `references.missing()` so stale index entries whose record
is no longer visible are dropped.

**Feature rule**: `product` requires `catalogue` and `blogPost` requires
`blog` (`blog_enabled`). `page` and `contentPage` have no gate. Disabled
kinds are omitted silently (never 404); if none remain, `{kinds: [],
results: []}` is returned without calling Meilisearch.

**Outages**: transient engine errors (`SEARCH_TRANSIENT_ERRORS`, logged at
WARNING) and `MeilisearchApiError` (logged at ERROR) answer `503
search_unavailable`. A search whose hits include a builder page also reads
the storefront's catalogue, to leave out the page types without an address:
while the storefront does not answer it is `503 storefront_unavailable`.

### How this complements `link-search`

`GET /api/v1/builder/link-search` (and the gateway's `find_link_targets`)
matches labels and slugs in Postgres in order to pick a link target.
`brain/search` is full-text search over content with Greeklish matching and
snippets. Both return the same `ReferenceKind` ref shapes (`{ref: hit.ref}`
is a valid link setting) and enforce the same `references.VISIBLE` existence
rule.

## `GET /api/v1/builder/brain/reviews`

Aggregates approved, published `ProductReview` rows (`status=TRUE`,
`is_published=True`) for visible products (`references.VISIBLE[PRODUCT]`) and
returns up to `BUILDER_BRAIN_REVIEW_EXCERPTS` (8) redacted excerpts. Behind
`feature_gates("product_reviews")`: answers `404` when product reviews are
switched off.

| Parameter | Rules |
|---|---|
| `product` | Optional positive product id (`400 invalid_review_summary`, `param: "product"`). A product outside `references.VISIBLE[PRODUCT]` answers `404`. |
| `q` | Optional case-insensitive substring of the comment, 2–200 characters (`400 invalid_review_summary`, `param: "q"`). Queries containing a phone number or email address (`core.utils.redaction.contains_contact_details`) are refused with `400 invalid_review_summary`, `param: "q"`. |
| `locale` | Optional language code filtering both totals and excerpts, matched after trimming and lower-casing. Must be one the store serves (`Tenant.served_locales`: `available_locales`, or the default language alone); anything else is `400 invalid_review_summary`, `param: "locale"`. Not `resolve_locale`: here `locale` is a filter, and its fall-back to the store's default language would answer `locale=de` with default-language totals presented as German. Omitted or blank means every language. |

Response: `{count, average, distribution: {"1": n, ..., "5": n}, excerpts: [{rating, text, locale, month, product: {kind: "product", id}}]}`.
`average` is on the five-star scale (`Avg("rate") / 2`, rounded to 1 decimal,
`null` when `count == 0`); star buckets map `ceil(rate / 2)`.

## Privacy and permissions

Review excerpts carry no review id, user, name, username, email or
`reviewer_label`. Before cutting to `BUILDER_BRAIN_SNIPPET_CHARS`, each
comment runs through `core.utils.redaction.redact(..., emails=True,
phones=True)` with the reviewer's full name, first name, last name, username,
email, email local part and phone (plus `.lower()`, `.upper()` and `.title()`
copies). Phone detection uses the shared libphonenumber matcher moved from
`devtools` to `core.utils.redaction.phone_spans`, which reads a number written
in local form in every region of `PHONENUMBER_SERVED_REGIONS` (default `GR,CY`),
so a Cypriot `99123456` is a phone too (in an excerpt it is redacted, in the
`q` search it is refused).

**Known limit**: `MIN_REDACTED_LENGTH = 6` in `core.utils.redaction`, so a
name part shorter than 6 characters is not matched on its own (the full name
is). First names are already treated as public on the storefront reviews
surface.

Both routes subclass `StaffView` with `queryset = BuilderDocument.objects.none()`
(`builder.view_builderdocument`), so store STAFF, ADMIN and OWNER, the
editor's `StaffBearer` token (scope `builder`), and AI apps with
`admin:builder:read` or `admin:builder:write` while `STAFF_AI_ACCESS_ENABLED`
is on may read. Customers (`403`) and anonymous callers (`401`) are refused.

## Out of scope here

Embeddings and hybrid search are tracked separately. The agent gateway
serves these routes as MCP tools: `get_brand_guide`, `search_store` and
`review_summary` on `/mcp/admin` (`internal/adminmcp/server.go` and
`internal/adminmcp/builder_tools.go`), and `search_store` and `review_summary` in
the page editor's assistant (`internal/adminmcp/editor.go`, whose read list
names both; it is not offered `get_brand_guide`, the assistant's prompt
already carries the brand guide). The `review_summary` handler answers
`unsupported` on both surfaces while the store has product reviews off. Those files are in the
`grooveshop-agent-gateway` repository.
