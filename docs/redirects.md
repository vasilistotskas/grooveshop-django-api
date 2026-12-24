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
both run.

| | Old address (`from_path`) | New address (`to_path`) |
|---|---|---|
| Stored as | percent-decoded, lower case, Unicode NFC, no trailing slash, no query | the path as written, with its query and fragment |
| Served as | the key of the map | ASCII, every existing escape kept (`encode_target`) |
| Refused | the home page, a query or fragment, over 512 characters | another host, over 2,000 characters |

Both accept a full `http(s)` address only on one of the store's own domains
(`TenantDomain`), and keep its path. Refused in both: anything not starting
with a single `/`, spaces, control characters, backslashes, `.` and `..`
segments and a `%` that starts no valid code. A redirect therefore cannot send
a visitor to another site.

## Which redirect answers

The request path is normalised like an old address. A redirect whose old
address is that path wins; otherwise one without a language prefix also answers
under each prefix (`/en/old` for `/old`), and its target gets the same prefix
unless it names a language itself. The storefront joins the request's query to
the target's own.

## No loops, no chains

Among the active redirects, a target that is itself redirected is refused (the
message names the final address), and a new redirect from an address that others
lead to moves those to its target in the same save. Every write that can change
where a redirect leads goes through `redirects.services` under one lock per
store, and a paste is all or nothing.

## The admin

Content → Redirects. ADMIN and OWNER add, paste, switch on and off and delete;
STAFF look (`tenant.role_scopes`). "Paste many" takes one `old new` pair per
line and saves nothing while any line is wrong. A store may have at most
`REDIRECTS_MAX_PER_STORE` redirects (environment, default 5,000), counting the
ones switched off.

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
