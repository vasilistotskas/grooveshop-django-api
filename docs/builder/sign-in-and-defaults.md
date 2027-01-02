# Page builder: signing in and the starter content

Read this before changing how staff get into the page editor, or what pages a new store or the demo
store starts with.

## Signing in to the editor

The editor runs on the store's own host, where nobody is signed in as staff. Staff are public-schema
identities, and a storefront session is a customer's. So the admin hands over a single-use ticket,
and the storefront trades it for a short-lived staff token (`src/builder/staff_session.py`).

1. In the store admin, **Content -> Edit storefront** (`admin:edit-storefront`,
   `src/builder/admin_views.py`, never cached) is for anyone with `builder.view_builderdocument`. It stores the staff
   id and admin session in Redis under a random key for `BUILDER_STAFF_TICKET_TTL_SECONDS` (60), then
   redirects to `https://<store>/_builder?ticket=<ticket>`.
2. The storefront's **server** posts `{ticket}` to `POST /api/v1/builder/staff-session`. The answer is
   `200 {token, expiresAt, staff: {id, name, role}}`. Any problem is `400 invalid_ticket`, one body
   whatever the cause. `role` is the membership role in this store, or `superuser`.
3. The storefront keeps the token in its own HttpOnly cookie and sends it as
   `Authorization: StaffBearer <token>`. `GET builder/staff-session` answers `{expiresAt, staff}`, read
   again now. The agent gateway checks an editor's token with it before running the assistant.
   `DELETE builder/staff-session` ends it.

`ADMIN` and `OWNER` edit. `STAFF` open the editor read only, and `role` tells the editor which:
`StoreStaffModelPermissions` refuses every write by a `STAFF` with `403`.

### Guarantees

Each has a test.

| Guarantee | How |
|---|---|
| **Single use** | `src/core/tickets.py` mints and spends the ticket (also used for WebSocket tickets) with Redis `GETDEL`, so of two requests one wins. The cache namespace is `strict:`, so an unreachable Redis raises instead of failing open |
| **Checked when spent** | The person must still be active staff who may see this store's pages. The admin session named by the ticket must still sign them in, with the same password and authenticator hash. The account row is locked from that check until the token is written |
| **One store** | The schema is part of the cache key, so a ticket from store A finds nothing on store B (`tests_mt/test_builder_staff_ticket.py`) |
| **Small token** | A `PlatformStaffToken` with `scope = builder`. It is not renewed by use, ends after `BUILDER_STAFF_SESSION_TTL_SECONDS` (8 hours), and is refused outside the `builder` URL namespace (`401 staff_token_scope`) |
| **Lives only with its admin sign-in** | Every request looks up the admin session the token names (`PlatformStaffToken.session_key`). Signed out, expired or replaced in that browser, the token answers `401`. When the session continues under a new key (a change of second factor, new recovery codes), tokens and unspent tickets follow (`staff_session.follow_admin_session`) |
| **Revocable** | Each request re-checks `is_staff` and the role, so removing the membership or deactivating the account ends a live session at once. A password change or reset and a change of the authenticator app delete the account's staff tokens |

A ticket travels in a URL, so it can reach a log or history entry. That is why it lives a minute and
works once. The storefront trades it at once and redirects without it.

The sign-in route has its own throttle scope, `builder_session`. Its one caller is our storefront for
every store, so the per-person budget of the platform login does not fit. The ticket is 256 random
bits, so the limit bounds load, not guessing.

## What is copied from the storefront

The storefront owns the blocks, so Django holds pinned **copies** of some of its files. The media
service's image limits are copied the same way ([`image-uploads.md`](../image-uploads.md)).

| Storefront source | Copy | Used by |
|---|---|---|
| `test/fixtures/builder/catalogue/` | `src/builder/catalogues/` | The block catalogue as each design is served it, `<design>.json`, and `default.json` for a store no design names. The seeds are derived against `default.json`; seed, demo page and real-catalogue tests run against each |
| `test/fixtures/builder/seeds/` | `src/builder/seeds/` | `builder.seeding`, as application data |

- `tests/fixtures/upstream-sources.lock.json` records the owner's commit and the git id of each source.
- Only `.github/scripts/sync_upstream_sources.py` writes the copies and the lock.
- `tests/unit/core/test_upstream_sources_pin.py` fails when a copy is not the pinned one. The weekly
  `upstream-sources.yml` workflow fails when the storefront's `main` has moved on.

To refresh: run the script, replay the builder tests, commit.

## Default documents for a new store

Provisioning (`tenant.provisioning`) calls `builder.seeding.seed_store`, which loads
`src/builder/seeds/` (each `{key, document, i18n}`):

- Each seed becomes a document whose draft equals its published content, with one version, and **one
  release** (number 1) holds them all. Today that is `template:home`, with fixed section ids.
- It makes no call to any service, so a storefront outage cannot leave a store without a homepage.
- A store that already has builder data is left alone.
- `tests/unit/builder/test_seeds.py` stands in for validation. It validates every seed against the
  catalogue snapshot and checks that derived block types and references equal what validation derives.

The store's design theme is installed separately
([`documents.md`](documents.md#where-a-store-s-theme-document-comes-from)).

## The demo store's pages

`src/devtools/demo_pages/` holds the demo store's home, about, contact and feedback pages, its footer
and its mobile menu, in the same shape, exported from production's demo store. Store-specific values
are placeholders:

- `{{image:<key>}}` names a committed demo asset (`src/devtools/demo_assets/manifest.lock.json`).
- `{{product:<slug>}}` becomes a product id.

`manage.py seed_demo_store` seeds them (step `pages`, after products and content pages,
`devtools.demo_store.pages.seed_pages`).

- **It never overwrites an editor's work.** It first asks `seeding.accepts_content()`. A store with
  changed builder data (a saved draft, named save, schedule, deleted page or a person's release) gets
  nothing, and the step reports `pages_left_alone`. A staging refresh restores production first, so the
  demo pages the editor keeps are safe there.
- **It checks before writing.** Every named product and every photograph with its `el` and `en` alt
  text (`PAGE_IMAGE_ALT`) is read first. Then each photograph goes into the media library, its id
  replaces the placeholder, and `seeding.seed_with_content` releases all documents in one release
  ("Demo content").
- **A concurrent editor is safe.** It locks every document row before checking that the store is
  untouched. A save in flight lands first and the seed writes nothing, or waits and is refused by its
  revision check.
- **It validates like a publish**, because this content names the store's records.
- A run that fails after the images are stored leaves only photographs in the library, never a page.
  Assets are found again by content hash, so the next run reuses them.

`tests/unit/devtools/test_demo_pages.py` holds the files to the pinned real catalogue.
