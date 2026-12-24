# Redirects

A store sends an old address to a new one: an old link, a printed QR code or a
search result of a previous site opens the right page instead of "not found".
No redirect exists until staff add one.

## Where a redirect answers

**Only where the storefront would answer 404.** A redirect never hides a live
page, so there is no list of protected addresses. Django stores and serves the
redirects (`src/redirects/`); the storefront looks a 404 up in them.

## The two forms

The rules are `src/redirects/paths.py`, and the storefront reads a request by
the same ones. `tests/fixtures/redirects/redirect-cases.json` holds the cases
both run: the storefront owns the file, and
`.github/scripts/sync_upstream_sources.py` copies and pins it.

| | Old address (`from_path`) | New address (`to_path`) |
|---|---|---|
| Stored as | percent-decoded, lower case, Unicode NFC, no trailing slash, no query | the path as written, with its query and fragment |
| Served as | the key of the map | ASCII, every existing escape kept (`encode_target`) |
| Refused | the home page, a query or fragment, over 512 characters | another host, over 2,000 characters as sent |

Both accept a full `http(s)` address only on a domain the store's pages are on
(`TenantDomain`, without its `api`, `assets` and `static` hosts), and keep its
path. Refused in both: anything not starting with a single `/`, spaces, control
characters, backslashes, `.` and `..` segments and a `%` that starts no valid
code. A redirect therefore cannot send a visitor to another site. The length
of a new address is counted as sent, where a Greek letter is six characters.

## Which redirect answers

The request path is normalised like an old address. A redirect whose old
address is that path wins. Otherwise one without a language prefix also answers
under each prefix (`/en/old` for `/old`): in a language the store serves, its
target gets the same prefix unless it names a language itself; a store that does
not serve the language has no page there, so the target stays as it is. A
redirect whose old address names a language answers that address alone. The
storefront joins the request's query to the target's own.

## No loops, one extra step at most

Among the active redirects:

- A loop is refused.
- A target that a **permanent** redirect sends on is refused, and the message
  names where to lead instead. A new permanent redirect from an address that
  others lead to moves those to its target in the same save.
- A **temporary** redirect is never skipped: nothing moves onto its target,
  and leading to its old address is allowed. That is one extra step for the
  visitor, and a second is refused. Pointing a permanent redirect past a
  temporary one would outlive it, because browsers and search engines keep a
  301.

The check covers both languages; a language with its own redirect for an
address is not asked. Taking such a redirect away (switching it off, renaming
or deleting it) can leave one extra step behind; a removal that would leave a
loop is refused and names the redirect to change first.

**A change of the store's languages can make a loop**, because it changes
which addresses a redirect answers: with `/x` to `/y` and `/en/y` to `/en/x`,
nothing loops until English is served. Saving the languages in the store's form
says which redirects now loop (`TenantAdmin.save_model`,
`services.looping_redirects`) and saves them all the same: the platform changes
them on its own host, where the store's redirects cannot be edited. The other
writers of the languages, the platform's store API and the demo store's
command, say nothing. A loop that is already there refuses no other write, so
each of several can be ended by itself.

Every write of the admin goes through `redirects.services` under one lock per
store, a paste is all or nothing, and a write of many rows bumps the store's
cache generation and queues IndexNow once (`redirects_changed`).

## The admin

Content → Redirects. ADMIN and OWNER add, paste, switch on and off and delete;
STAFF look (`tenant.role_scopes`). "Paste many" takes one `old new` pair per
line and saves nothing while any line is wrong. A store may have at most
`REDIRECTS_MAX_PER_STORE` redirects (environment, default 5,000), counting the
ones switched off. The active redirects are public (below), and the help text
says so.

## What the storefront reads

`GET /api/v1/redirects` (public, per store):

```json
{"/old-page": {"to": "/products/12/new", "permanent": true}}
```

Active redirects only. `permanent` is a 301, otherwise a 302. Django keeps the
answer under the store's cache generation
(`REDIRECTS_MAP_CACHE_SECONDS`), which every save and delete bumps, and the
`redirects` cache surface then purges the storefront's cached function
`redirectMap`.

With IndexNow on, a saved or deleted redirect queues its old address
(`docs/indexnow.md`).

## Old addresses of a WordPress or WooCommerce site

`/post-name/`, `/2024/05/post-name/`, `/product/name/`,
`/product-category/a/b/`, `/feed/` and `/wp-content/uploads/...` are one line
each. `/?p=123` is not covered: the home page answers it. There are no
wildcards. An old domain is added as one of the store's domains, which moves its
addresses path for path, and then these rules apply.
