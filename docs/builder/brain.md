# Page builder: store brain retrieval

Two read-only endpoints give the storefront editor's assistant and the `/mcp/admin` tools facts from
one store's catalogue, blog, pages and reviews. Read this before changing what they search, what
they return, or how their indexes are filled.

| File | What it does |
|---|---|
| `src/builder/brain.py` | The federated search and the review summary |
| `src/builder/views/brain.py` | Parameter checks and permissions |
| `src/builder/models.py` (`BuilderPageText`), `src/builder/page_text.py` | The plain text of released pages |
| `src/builder/storefront.py` (`pinned_catalogue`) | Which settings of a block are text |
| `src/builder/management/commands/rebuild_page_text.py` | Rebuild the page texts by hand |
| `src/page_config/models.py` (`ContentPageTranslation`), `src/page_config/signals.py` | Content page indexing |
| `src/core/utils/redaction.py` | Redaction of personal details |

The code wins over this page.

## The four indexes

Each store has four Meilisearch indexes, prefixed `{schema}__`. All use the typo tolerance
`{oneTypo: 4, twoTypos: 8}` and `searchCutoffMs: 1500`.

| Kind (`ReferenceKind`) | Model | Title field | Text field | Ref `id` |
|---|---|---|---|---|
| `product` | `product.ProductTranslation` | `name` | `description` | `int(master_id)` |
| `blogPost` | `blog.BlogPostTranslation` | `title` | `body` | `int(master_id)` |
| `page` | `builder.BuilderPageText` | `title` | `body` | `name` (the key after `:`) |
| `contentPage` | `page_config.ContentPageTranslation` | `title` | `body` | `slug` |

- `BuilderPageText` holds the plain text of each released `page:*` and `template:*` document, per served
  language. `published.resolve_document` merges the language overlay and drops disabled blocks. The
  extraction then follows the `translatable` pointers of the pinned design catalogue
  (`src/builder/catalogues/`) and strips HTML from `rich_text`. It never calls the storefront.
  `body` is capped at `BUILDER_PAGE_TEXT_MAX_CHARS` (20000).
- `ContentPageTranslation` is an `IndexMixin` model. It indexes `slug`, `title`, the HTML-stripped `body`
  and Greeklish shadows, for live content pages (`master.is_live`).

## Keeping the indexes fresh

| Change | What refreshes the index |
|---|---|
| A release of any kind (publish, rollback, page delete, schedule, seeding) | `create_release` calls `page_text.rebuild`, which saves only changed rows and records the catalogue hash (`BuilderRelease.page_text_catalogue_hash`) |
| A deploy that pins another catalogue | The PostSync hook (`manage.py after_release`, [`migrations.md`](../migrations.md)) runs `rebuild_page_text --all-tenants --stale` |
| A content page is published, unpublished, scheduled or renamed | `page_config.signals`, on `post_save` and `went_live` |
| A content page translation is saved or deleted | The `IndexMixin` signals. Deleting the page removes its documents |

- The `--stale` run covers suspended stores. A store whose release already names the pinned hash is
  left alone. One store's failure does not stop the others or fail the deploy; the hook's log says it.
- A new block type gets its text at that deploy, without a publish.
- Settings and full syncs reach both models too: `meilisearch_apply_settings` (PreSync),
  `meilisearch_sync_all_indexes`, the daily 02:00 sync, and tenant provisioning.

**Rebuild by hand** after a deploy whose step failed, and after a change to the code that reads the
texts (`page_text.extract`, `BUILDER_PAGE_TEXT_MAX_CHARS`), which the catalogue hash does not show.
Steps 2 and 3 can also be left to the daily sync.

1. `uv run python manage.py rebuild_page_text --all-tenants` (without `--stale` it reads every store's
   pages again)
2. `uv run python manage.py meilisearch_sync_index builder.BuilderPageText --all-tenants`
3. `uv run python manage.py meilisearch_sync_index page_config.ContentPageTranslation --all-tenants`

## `GET /api/v1/builder/brain/search`

One federated query over the bound store's indexes, never cached. In the public schema it is a `404`
before Meilisearch is called.

| Parameter | Rules |
|---|---|
| `q` | Required, stripped, at most 200 characters. Shorter than `BUILDER_BRAIN_SEARCH_MIN_CHARS` (2) returns nothing without calling Meilisearch |
| `kinds` | Comma-separated subset of `product`, `blogPost`, `page`, `contentPage`. Default all |
| `locale` | A language the store serves (`Tenant.served_locales`). Anything else falls back to the store's `default_locale` |
| `limit` | `1` to `BUILDER_BRAIN_SEARCH_MAX_LIMIT` (10), default 5 |

A bad `q`, `kinds` or `limit` is `400 invalid_brain_search`, with `param` naming it.

The response is `{kinds, results: [{kind, ref: {kind, id}, title, snippet, locale, source?}]}`. A `page`
hit has `source`, `page` or `template`. The snippet is Meilisearch's crop when present, else the plain
field, cut on a word boundary to `BUILDER_BRAIN_SNIPPET_CHARS` (300). Each hit is checked with
`references.missing`, so a stale index entry for a record that is no longer visible is dropped.

- `product` needs the `catalogue` feature and `blogPost` needs `blog`. A disabled kind is left out, never
  a `404`. With no kind left the answer is empty.
- A transient or API error from Meilisearch is `503 search_unavailable`.
- A search with page hits also reads the storefront's catalogue, to leave out page types without an
  address. While the storefront does not answer it is `503 storefront_unavailable`.

`link-search` (and the gateway's `find_link_targets`) matches labels and slugs in Postgres to pick a link
target. `brain/search` searches content, with Greeklish matching and snippets. Both return the same
ref shape, so `{ref: hit.ref}` is a valid link setting.

## `GET /api/v1/builder/brain/reviews`

Aggregates approved, published `ProductReview` rows of visible products and returns up to
`BUILDER_BRAIN_REVIEW_EXCERPTS` (8) redacted excerpts. It is a `404` while product reviews are switched
off.

| Parameter | Rules |
|---|---|
| `product` | Optional positive product id. A product that is not visible is a `404` |
| `q` | Optional case-insensitive substring of the comment, 2 to 200 characters. A query with a phone number or email address is refused |
| `locale` | Optional filter for totals and excerpts, a language the store serves, ignoring case and spaces. Omitted means every language |

A bad parameter is `400 invalid_review_summary`, with `param` naming it. An unserved `locale` is refused
rather than replaced by the default, which would present default-language totals as that language.

The response is `{count, average, distribution: {"1": n, ..., "5": n}, excerpts: [{rating, text,
locale, month, product: {kind: "product", id}}]}`. `average` is out of five, to one decimal, and `null`
when `count` is 0. The stars are `ceil(rate / 2)`.

## Privacy

- Excerpts carry no review id, user, name, username, email or `reviewer_label`.
- Each comment goes through `redact(..., emails=True, phones=True)` before it is cut, with the
  reviewer's names, username, email, local part and phone.
- Phone detection reads a number written in local form in every region of
  `PHONENUMBER_SERVED_REGIONS` (`GR,CY`), so a Cypriot `99123456` counts.
- **Known limit:** `MIN_REDACTED_LENGTH` is 6, so a shorter name part is not matched on its own. The
  full name is. First names are already public on the storefront's reviews.

## Who may call

Both routes need `builder.view_builderdocument`: store `STAFF`, `ADMIN` and `OWNER`, the editor's
`StaffBearer` token, and AI apps with `admin:builder:read` or `admin:builder:write` while
`STAFF_AI_ACCESS_ENABLED` is on. A customer gets `403`, an anonymous caller `401`.

## In the agent gateway

The gateway (`grooveshop-agent-gateway`, `internal/adminmcp/`) offers these routes as tools:
`search_store` and `review_summary`, on `/mcp/admin` and in the editor's assistant. `/mcp/admin` also
has `get_brand_guide`, which the editor's assistant does not need, because its prompt already holds
the guide. `review_summary` answers `unsupported` while the store has product reviews off.
