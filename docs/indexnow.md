# IndexNow

IndexNow tells search engines that a public page of a store was created, changed, moved or removed, instead
of waiting for them to crawl it. Read this before you change what is announced about a product, a blog post,
a category or a page of the page builder.

| File | What it does |
|---|---|
| `src/indexnow/signals.py` | Queues product, post and redirect changes |
| `src/indexnow/categories.py` | Queues category pages |
| `src/indexnow/releases.py` | Queues page builder pages (`ANNOUNCED`) |
| `src/indexnow/service.py` | The switch, the queue, the URLs and the POST |
| `src/indexnow/tasks.py` | `submit_pending_urls`, one run per store |
| `src/indexnow/models.py` | `PendingUrl`, the queue |
| `src/tenant/models/tenant.py` | `Tenant.indexnow_key`, `published_indexnow_key` |
| `src/tenant/validators.py` | `generate_indexnow_key` and the key pattern |
| `src/core/utils/tenant_urls.py` | Builds the storefront URLs |

## Turn it on

The store setting `INDEXNOW_ENABLED` is **off by default**. It is a server-side switch (class (s) in
[store-features.md](store-features.md)): no client reads it, and it is not in `features`.

Each store has its own key, `Tenant.indexnow_key`: a UUID's 32 hex characters, made with the store. The
key is public by design. Platform staff can replace it on the tenant's Marketing tab.

`GET /api/v1/tenant/resolve` carries `indexnowKey`: the key while the switch is on, otherwise `""`, and
always `""` for the control plane. The storefront serves `/<indexnowKey>.txt` with the key as its body.
Changing the switch invalidates the resolve cache (`tenant.signals.bump_generation_on_agent_setting_change`). The
field is optional in the schema.

## What is announced

| Page | Announced when | Address |
|---|---|---|
| Product | `active` and not deleted | `/products/{id}/{slug}` (`Product.storefront_path`) |
| Blog post | Live (`is_live`: `is_published`, with `published_at` empty or past) | `/blog/post/{id}/{slug}` (`BlogPost.storefront_path`) |
| Product category | It and every category above it are active | `/products/category/{id}/{slug}` |
| Blog category | Always | `/blog/category/{id}/{slug}` |
| A store's own builder page | A release adds, changes or removes it | `/<slug>` |
| A catalogue page type | A release changes it and `ANNOUNCED` names it | The address in `ANNOUNCED` |
| Redirect | Saved, switched or removed | Its old address; a renamed one under both ([redirects.md](redirects.md)) |

### Products and posts (`indexnow.signals`)

Queued on:

- a save of a published page, or of one of its translations;
- the save that unpublishes or soft-deletes it, or moves a live post's date into the future;
- a hard delete.

A page saved under another slug is queued under both addresses, because the old one answers a permanent
redirect. A draft, an inactive product, a future-dated post and a save that touches only `view_count` or
`updated_at` queue nothing, so an address never leaves the store before its page exists.

A post saved with a future `published_at` goes live with no save. The publication sweep (`core.publication`,
beat entry `release-due-publications`, every minute per store, its position a durable `core.SweepCursor` row)
sends `went_live` when the date passes, and
the post is queued then. A queue write that fails there fails the sweep, which repeats its window, so the
post is not skipped.

### Categories (`indexnow.categories`)

A save compares the category pages before and after it and queues every page that came, went or moved, plus
the saved category's own.

- So switching a category off or on, or moving it under a hidden one or out of it, queues the whole branch.
- A save of a translation queues its page.
- A save that changes only the order queues nothing.
- A delete reads the pages once, however many categories go with it.

### Builder pages (`indexnow.releases`)

Each release (publish, rollback, scheduled publish, deleted page) is compared with the one before it.

- Nothing is queued for a release of the same versions, or for a change of a theme, header or footer.
- Nothing is queued for templates that lay out other records' pages or a message, or for `/feedback`,
  `/gift-cards`, `/search` and `/withdrawal`, which the storefront keeps out of search engines.
- The storefront's catalogue says none of this, so `ANNOUNCED` holds the table. A new page type fails
  `tests/unit/indexnow/test_releases.py` until you put it in one of the two groups.

## What is not announced

- A page that answers 404 because a store feature is off: products, their categories and `/products`
  (`catalogue`); posts, their categories, `/blog` and `/blog/categories` (`blog`); `/offers`
  (`promotions`); `/loyalty-program` (`loyalty`).
- Switching a whole feature or its plan off or on. A crawl finds the pages gone or back.
- A category page whose list of products or posts changed, and the policy pages (`/info/...`).
- The pages under a category moved within the open tree, although their breadcrumbs changed.
- A `queryset.update()`, which emits no signal. A bulk soft delete or restore is announced, because it goes
  row by row (`src/core/mixins/soft_delete.py`).

## Queue and send

- The queue is `indexnow.PendingUrl`, one row per path in the store's schema.
- The row is written in the transaction of the save, so a change that rolls back is not announced.
- A page that changes many times before the next run is announced once, and so is each product of a file
  import.
- A failed queue write is logged and never fails the save.

The beat entry `submit-indexnow-urls` runs every 30 minutes and fans out `submit_pending_urls` to every
active store.

- One run is **at most one POST per store**, with the oldest waiting paths up to the protocol's 10,000 URLs.
  The rest wait for the next run.
- Each path is sent on the **primary domain**, once per language the store serves
  (`tenant_storefront_locales`, `get_tenant_frontend_url`), percent-encoded at sending.
- A language a product has no translation in is still sent.
- A redirect whose old address names a language (`/en/...`) is sent as that URL alone.
- A store with no primary domain sends nothing.
- While the switch is off, a run drops the store's queue, so turning it on does not announce old changes.

## Failures

The task retries `TRANSIENT_ERRORS` and `TRANSIENT_HTTP_ERRORS` three times, with backoff from 60 s.
`core.retry` decides per response:

| Response | What happens |
|---|---|
| 5xx, 408, 429 | Retried. The batch stays queued, so the next run sends it anyway |
| Any other 4xx | Not retried. The batch is deleted and logged at `ERROR` |

A refused batch is logged as `IndexNow refused the notification and it will not be repeated`, with the
store, the status and the count, because the same URLs would be refused on every run. The task failure is
stored like any other ([celery-results.md](celery-results.md)).

## Settings

- `INDEXNOW_ENDPOINT` (default `https://api.indexnow.org/indexnow`) and `INDEXNOW_TIMEOUT_SECONDS`
  (environment).
- The staging anonymiser (`src/devtools/anonymise/rules.py`) forces `INDEXNOW_ENABLED` off and deletes the
  queue, so a staging copy announces nothing.

## The protocol

From the IndexNow [documentation](https://www.indexnow.org/documentation) and
[FAQ](https://www.indexnow.org/faq):

- A POST of JSON `{"host", "key", "urlList"}` with `Content-Type: application/json; charset=utf-8`.
- One endpoint is enough: `https://api.indexnow.org/indexnow` reaches every participating engine.
- Every URL is on `host`. At most 10,000 URLs per POST.
- The key is 8 to 128 characters of `a-z A-Z 0-9 -`. A public UTF-8 file `https://<host>/<key>.txt` holding
  the key proves ownership. The file is at the host root, so no `keyLocation` is sent.
- `200` is success. `202` means received, key validation pending.
- `400` bad format, `403` key not valid, `422` a URL not on the host or a key not matching the schema,
  `429` too many requests.
- Submit removed and redirected pages too (404 and 410), so the engine drops them.
- Wait at least 5 minutes before resubmitting a frequently updated page.

## Tests

- `tests/unit/indexnow/`: what is queued, the request body, the 10,000 limit, failures and retries.
- `tests/unit/core/test_publication.py`: the publication sweep.
- `tests/unit/tenant/test_indexnow_key.py`: the key and the optional field.
- `tests_mt/test_indexnow_isolation.py`: two real store schemas.
