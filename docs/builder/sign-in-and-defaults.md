# Page builder: signing in and the starter content

## Signing in to the editor

The editor runs on the store's own host, where nobody is signed in as staff
(staff are public-schema identities; a storefront session is a customer's).
`src/builder/staff_session.py`:

1. Store admin, **Content -> Edit storefront** (`admin:edit-storefront`,
   `src/builder/admin_views.py`; for a holder of `builder.view_builderdocument`,
   so every role: ADMIN and OWNER edit in the editor, STAFF open it read only,
   and the session's `role` tells the editor which; `never_cache`).
   It stores the staff id and their session in Redis under a random key for
   `BUILDER_STAFF_TICKET_TTL_SECONDS` (a minute) and redirects to
   `https://<store>/_builder?ticket=<ticket>`.
2. The storefront's SERVER posts `{ticket}` to `POST /api/v1/builder/
   staff-session` and answers `200 {token, expiresAt, staff: {id, name,
   role}}`; any problem is `400 invalid_ticket`, one body whatever the
   cause. `role` is the membership role in this store, or `superuser`.
3. The storefront keeps the token in its own HttpOnly cookie and sends it as
   `Authorization: StaffBearer <token>`. `GET builder/staff-session` (that
   token) answers `{expiresAt, staff}` read again now (the agent gateway
   checks an editor's token with it before it runs the assistant);
   `DELETE builder/staff-session` ends it.

Security properties, each with a test:

- **Single use.** The ticket is minted and spent by `src/core/tickets.py`, the
  helper the WebSocket ticket uses too: Redis `GETDEL`, one round trip, so of
  two requests with the same ticket one wins. Tickets live under the `strict:`
  cache namespace, so an unreachable Redis raises instead of failing open.
  Intercepting it after use gains nothing, and unused it dies in a minute.
- **Checked when spent, not when minted.** The person must still be an
  active staff account with the right to see this store's pages (the role
  backend, through the provenance stamp), so a membership lost in between is
  `invalid_ticket`. The ticket also names the admin session it came from
  (`tickets.StaffSignIn`), which must still sign the person in, and carries the hash
  that session was checked against, so it ends with a sign-out and with a change of
  the password or the authenticator app. The account's row is held from that check
  until the token is written. A STAFF session is read only: `StoreStaffModelPermissions`
  refuses every write by role (`403`), exactly as for a signed-in STAFF.
- **One store.** The cache key function puts the schema in every key, so a
  ticket minted on store A finds nothing on store B
  (`tests_mt/test_builder_staff_ticket.py`).
- **A token that stays small.** It is a `PlatformStaffToken` with
  `scope = builder` (`tenant.enum.StaffTokenScope`): knox's auto-refresh
  would push any token to its seven-day lifetime, so
  `PlatformStaffTokenAuthentication` does not renew a builder token (it ends
  at `BUILDER_STAFF_SESSION_TTL_SECONDS`, eight hours by default) and refuses it on
  every route outside the `builder` URL namespace (`401 staff_token_scope`).
- **It works only while its admin sign-in exists.** The token names the admin
  session it was opened from (`PlatformStaffToken.session_key`), and every request
  looks that session up in the store: signed out, run out, or replaced by another
  sign-in in the same browser, the editor's token answers 401. When the session goes
  on under a new key (a change of the second factor begins with one, and new recovery
  codes end nothing), the editors and an unspent ticket go on with it
  (`staff_session.follow_admin_session`).
- **Revocation.** The authenticator re-checks `is_staff` and the role in this
  store on every request, so removing the membership, clearing `is_staff` or
  deactivating the account ends a live session at once. A password change or
  reset (`src/admin/forms.py`, `src/admin/password_reset.py`) and a change or
  removal of the authenticator app (`src/admin/staff_mfa.py`) delete the
  account's staff tokens; logout deletes the one in use.
- **A ticket is in a URL**, so it can reach a log or a history entry; that is
  why it lives a minute and is single use. The storefront should trade it at
  once and redirect without it.
- The sign-in route has its own throttle scope (`builder_session`): its one
  caller is our storefront, for every store, so the per-person budget of the
  platform login does not fit; a ticket is 256 random bits, so the limit
  bounds load, not guessing.

## What is copied from the storefront

The storefront owns the blocks, so these are pinned COPIES of its
files (the media service's image limits are copied the same way, see
[`docs/image-uploads.md`](../image-uploads.md)):

| Source | Copy | Used by |
|---|---|---|
| `test/fixtures/builder/catalogue/` | `src/builder/catalogues/` | the block catalogue as each design is served it (`<design>.json`; `default.json` for every store whose schema no design names): `builder.seeding` derives the seeds against `default.json`, and the seeds, demo pages and real-catalogue tests run against each design's |
| `test/fixtures/builder/seeds/` | `src/builder/seeds/` | `builder.seeding`: application data |

`tests/fixtures/upstream-sources.lock.json` names each owner's commit and
the git id of each source (the tree id of a directory, the blob id of a file).
Only `.github/scripts/sync_upstream_sources.py` writes the copies and the
lock; `tests/unit/core/test_upstream_sources_pin.py` fails when a copy is
not the pinned one, and the weekly `upstream-sources.yml` workflow fails when
an owner's `main` has moved on. A refresh is: run the script, replay the
builder tests, commit.

## Default documents for a new store

`src/builder/seeding.py` loads `src/builder/seeds/*.json` (each `{key, document,
i18n}`). Provisioning (`tenant.provisioning`, step "page builder")
stores each as a document whose draft equals its published content, one
version, and ONE release (number 1) holding them all (`src/builder/seeds/`:
`template:home`, with fixed section ids). It calls no service, so a
storefront outage cannot leave a store without its homepage, and a store that
already has builder data is left alone. What stands in for validation is
`tests/unit/builder/test_seeds.py`, which validates every seed against the
catalogue snapshot and checks the values `seeding` derives (block types,
references) equal what validation derives.

## The demo store's pages

`src/devtools/demo_pages/*.json` are the demo store's pages and menus (home,
about, contact, feedback, the footer and the mobile menu) in the same
`{key, document, i18n}` shape, exported from production's demo store. What
differs per store is a placeholder: `{{image:<key>}}` names a committed demo
asset (`src/devtools/demo_assets/manifest.lock.json`), and
`{{product:<slug>}}` a product id. `manage.py seed_demo_store` (step `pages`,
after products and content pages, calling `devtools.demo_store.pages.seed_pages`)
checks `seeding.accepts_content()` first: a store whose builder data someone
changed (a draft saved, a named save, a schedule, a deleted page or a person's
release) gets no library image and no page, and the step reports
`pages_left_alone`. On a store with no builder data or only the untouched
defaults, `seed_pages` checks every named product and reads every needed
photograph and its `el`/`en` alt text (`PAGE_IMAGE_ALT`) before writing
anything; it then stores each photograph in the store's media library with its
alt text, writes the asset's id into the placeholders, and calls
`seeding.seed_with_content`, which releases all documents in ONE release (note
"Demo content"). A staging refresh restores production first, so there it
never overwrites the demo pages the editor keeps. It holds every document row
(in key order) before it checks that the store is untouched, so an editor's
save in flight either lands first and the seed writes nothing, or waits and is
then refused by its revision check; a document it does not hold it inserts,
never adopts. Unlike the defaults, this
content names the store's records, so every document is validated against the
store's catalogue, references included, like a publish. The library images are
stored BEFORE the release, and stored assets are found again by content hash,
so a run that fails afterwards (the storefront not answering, a document
refused, an editor saving in between) leaves at most those photographs in the
library, never a page, and the next run reuses them instead of storing copies.
`tests/unit/devtools/test_demo_pages.py` holds the files to the pinned real
catalogue.
