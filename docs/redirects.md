# Redirects

A store sends an old address to a new one, so an old link, a printed QR code or a search result of a
previous site opens the right page instead of "not found". Read this before you change how a redirect is
checked, stored or answered, here or in the storefront. No redirect exists until staff add one.

Django stores and serves the redirects (`src/redirects/`). The storefront looks a 404 up in them.

| File | What it does |
|---|---|
| `src/redirects/paths.py` | How an address is read and which redirect answers it |
| `src/redirects/addresses.py` | What staff may type, and the stored forms |
| `src/redirects/services.py` | Every write, and the loop and chain checks |
| `src/redirects/views.py` | The public read |
| `src/redirects/admin.py` | The admin page and the paste dialog |

## When a redirect answers

**Only where the storefront would answer 404.** A redirect never hides a live page, so there is no list of
protected addresses.

The request path is normalised like an old address. Then:

- A redirect whose old address is that path wins.
- Otherwise, a redirect without a language prefix also answers under each prefix: `/old` answers
  `/en/old`. If the store serves that language, the target gets the same prefix, unless it names a language
  itself. If the store does not serve it, the target stays as it is.
- A redirect whose old address names a language answers that address alone.
- The storefront joins the request's query to the target's own.

## The two addresses

| | Old address (`from_path`) | New address (`to_path`) |
|---|---|---|
| Stored as | Percent-decoded, lower case, Unicode NFC, no trailing slash, no query | The path as written, with its query and fragment |
| Served as | The key of the map | ASCII, every existing escape kept (`encode_target`) |
| Refused | The home page, a query or fragment, over 512 characters | Over 2,000 characters as sent |

- Both are a path starting with a single `/`, or a full `http(s)` address on a domain the store's pages are
  on (`store_hosts`, not its `api`, `assets` or `static` hosts). Only the path of a full address is kept.
- Both refuse spaces, control characters, backslashes, `.` and `..` segments and a `%` that starts no
  valid code. So a redirect cannot send a visitor to another site.
- The new address's length is counted as sent, where a Greek letter is six characters.

The storefront reads a request by the same rules as `paths.py`. Both run the cases in
`tests/fixtures/redirects/redirect-cases.json`. The storefront owns that file, and
`.github/scripts/sync_upstream_sources.py` copies and pins it.

## Loops and chains

Among the active redirects:

| Case | What happens |
|---|---|
| A write would make a loop | Refused |
| The target is sent on by a **permanent** redirect | Refused; the message names where to lead instead |
| A new permanent redirect from an address that others lead to | They move to its target in the same save |
| The target is sent on by a **temporary** redirect | Allowed, as one extra step. A second step is refused |
| Removing or switching off a redirect would leave a loop | Refused; the message names the redirect to change first |

Nothing is ever moved past a temporary redirect, because browsers and search engines keep a 301 after the
temporary move ends.

- The check covers both languages. A language that has its own redirect for an address is not asked about
  that address.
- Removing, renaming or switching off such a language redirect can leave one extra step behind.
- A loop that is already there refuses no other write, so each of several loops can be ended by itself.

**A change of the store's languages can make a loop**, because it changes which addresses a redirect
answers. With `/x` to `/y` and `/en/y` to `/en/x`, nothing loops until the store serves English.

- Saving the languages in the store's admin form names the redirects that now loop
  (`TenantAdmin.save_model`, `services.looping_redirects`) and saves anyway: the platform changes languages
  on its own host, where the store's redirects cannot be edited.
- The platform's store API and the demo store's command change languages too, and say nothing.

## Write a redirect

Every admin write goes through `redirects.services`, under one lock per store.

- A paste is all or nothing.
- A write of many rows bumps the store's cache generation and queues IndexNow once (`redirects_changed`).

In the admin it is Content, then Redirects.

- ADMIN and OWNER add, paste, switch on and off, and delete. STAFF can only look (`tenant.role_scopes`).
- "Paste many" takes one `old new` pair per line and saves nothing while any line is wrong.
- A store has at most `REDIRECTS_MAX_PER_STORE` redirects (environment, default 5,000), switched-off ones
  included.
- The active redirects are public, and the form's help text says so.

## What the storefront reads

`GET /api/v1/redirects` is public, per store, and returns the active redirects only:

```json
{"/old-page": {"to": "/products/12/new", "permanent": true}}
```

`permanent` means a 301, otherwise a 302.

- Django caches the answer under the store's cache generation for `REDIRECTS_MAP_CACHE_SECONDS`. Every save
  and delete bumps the generation.
- The `redirects` cache surface then purges the storefront's cached function `redirectMap`.
- With IndexNow on, a saved or deleted redirect queues its old address ([indexnow.md](indexnow.md)).

## Old addresses of a WordPress or WooCommerce site

- `/post-name/`, `/2024/05/post-name/`, `/product/name/`, `/product-category/a/b/`, `/feed/` and
  `/wp-content/uploads/...` each take one redirect line.
- `/?p=123` is not covered, because the home page answers it.
- There are no wildcards.
- Add an old domain as one of the store's domains. That moves its addresses path for path, and then these
  rules apply.
