# What's New (`releases`)

Store staff see a plain-words What's New feed inside the admin. Entries live as
bilingual YAML files committed in each service repository (`whats-new/<slug>.yaml`)
and are synced into Django when their release is live in an environment.

## Pipeline

1. A feature PR adds one YAML file under `whats-new/<slug>.yaml` in the
   repository that completes the change for its users.
2. CI validates the YAML file against `whats-new/entry.schema.json` and the
   canonical terminology glossary `whats-new/glossary.yaml`.
3. When a deployment becomes live, the deployment recorder sends the full
   desired state for that environment to `PUT /api/v1/internal/releases/sync`.
4. Django validates every entry in memory against the generated schema, upserts
   `Release` and `WhatsNewEntry` rows in a single transaction, and withdraws any
   entry absent from the batch.

## Entry file and generated schema

- Schema builder: `src/releases/schema.py` (`build_entry_schema`,
  `render_entry_schema`).
- Management command: `src/releases/management/commands/whats_new_schema.py`
  (`uv run python manage.py whats_new_schema`), which writes the committed
  `whats-new/entry.schema.json`.
- Freshness test: `tests/unit/releases/test_schema.py` fails whenever the
  committed `whats-new/entry.schema.json` drifts from the live enums,
  `settings.LANGUAGES`, or `tenant.features.STORE_FEATURES`.
- Terminology glossary: `whats-new/glossary.yaml`.

Required keys: `kind`, `area`, `audience`, `feature` (a `STORE_FEATURES` key or
`null`), and one `{title, body}` object for every code in `settings.LANGUAGES`
(`title` <= 80 chars, `body` <= 280 chars, plain text). Optional keys: `guide`
(English admin-guide path `/admin/...`) and `requires` (list of `<repo>#<pr>`
dependencies). Extra keys are rejected.

## Models and read watermark

- `src/releases/models.py`: `Release` and `WhatsNewEntry` (parler
  `TranslatableModel` with `WhatsNewEntryTranslation`), registered in
  `SHARED_APPS` only (`src/settings/application.py`), living in the `public`
  schema. `feature` stores `""` when un-gated (ingest maps JSON `null` to `""`)
  to keep string columns non-nullable.
- `src/releases/enum.py`: `Environment`, `Service`, `Kind`, `Area` (reusing the
  sidebar section strings from `src/admin/navigation.py`), `Audience`, and
  `STORE_FEATURE_CHOICES`.
- `src/releases/managers.py`: `ReleaseManager` and `WhatsNewEntryManager`
  (`for_list()` prefetches translations and `release`; `live()` filters
  `withdrawn_at__isnull=True`).
- Read watermark: `UserAccount.whats_new_seen_at` in `src/user/models/account.py`
  (`DateTimeField(default=timezone.now, db_default=Now())`). Existing accounts
  receive the migration timestamp; new accounts start with nothing unread.

## Sync endpoint

- Path: `PUT /api/v1/internal/releases/sync`
- Source: `src/releases/sync.py` (`sync_releases_payload`,
  `handle_sync_request`), `src/releases/views.py`, `src/releases/urls.py`, and
  the pre-tenant route table in `src/tenant/internal.py`
  (`InternalRoutesMiddleware`).
- Auth: `X-Internal-Token` header compared in constant time on bytes against
  `settings.RELEASES_SYNC_SECRET` (`src/settings/domain.py`) via
  `tenant.internal.is_internal_caller`. Missing/wrong token or an empty secret
  answers 404 so the endpoint does not advertise itself. Excluded from
  `schema.yml`.
- Environment check: `src/releases/environment.py` (`expected_sync_environment`).
  In `production` and `staging`, the body's `environment` must match
  `settings.SYSTEM_ENV`; in `dev` and `ci`, either enum value is accepted.
- Atomicity: every entry is validated before any write. The first error returns
  `422` with `{detail, code: "invalid_entry", entry: <id or null>}` and applies
  nothing. On success, returns `204`.
- Lifecycle:
  - New `entry_id`: created with `published_at = now` and `release` pointing to
    its service's current `Release`.
  - Existing `entry_id`: fields and every `settings.LANGUAGES` translation are
    updated; `published_at` and `release` stay untouched.
  - Absent `entry_id`: `withdrawn_at` is set to `now` once (subsequent syncs do
    not overwrite it).
  - Returning `entry_id`: `withdrawn_at` is cleared while `published_at` stays
    untouched.

## Visibility rule and unread count

- Source: `src/releases/visibility.py` (`visible_entries(request)`,
  `unread_count(request)`).
- An entry is visible when:
  1. `withdrawn_at` is null and `environment` matches `active_environment()`.
  2. `audience` is at or below the user's role in the current store
     (`STAFF < ADMIN < OWNER` via `tenant.membership.get_membership`).
     `platform` entries are shown only in the control plane (public schema,
     platform superuser).
  3. On a store host, `feature` is empty or `admin.features.store_features(request)`
     admits it via `StoreFeatures.shows(..., kind=Kind.SETUP)` — i.e.
     `Availability.LIVE`, or `Availability.SETTING_OFF` when the user holds
     `CONFIGURE_PERMISSION`.
- `unread_count(request)` counts `visible_entries(request)` with
  `published_at > request.user.whats_new_seen_at`.

## CI checks and PR declaration

- **Entry validator**: `scripts/whats_new_check.py` (PEP 723 `uv run --script`
  inline script). For every `whats-new/<slug>.yaml` in the checked repository
  (ignoring `README.md`, `entry.schema.json`, and `glossary.yaml`), it enforces:
  1. valid single-mapping YAML matching `whats-new/entry.schema.json` (Draft
     2020-12);
  2. filename matches `^[a-z0-9]+(-[a-z0-9]+)*\.yaml$` and slugs are unique
     case-insensitively;
  3. glossary rule from `whats-new/glossary.yaml`: when the English `title` or
     `body` uses a glossary term (case-insensitive, whole word), the Greek
     `title` or `body` must contain its approved Greek form;
  4. no placeholder text (`TODO`, `TBD`, `XXX`, `lorem ipsum`,
     case-insensitive) in any `title` or `body`;
  5. `requires` entries are `<repo>#<n>` naming one of the four public
     services (django-api, storefront-ui-node-nuxt, agent-gateway,
     media-stream): the publisher can only hold an entry for a pull request
     whose repository's live tag it reads, and a workflow token cannot read
     the private docs and infrastructure repositories. With `--check-prs` each
     resolves against the GitHub REST API.
- **PR declaration validator**: `scripts/whats_new_declaration.py`. Pull
  requests whose title starts with `feat`, `fix`, or `perf` (Angular format,
  optional scope and `!`) must include exactly one line in the PR body:
  - `What's new: whats-new/<slug>.yaml` — the declared file must be among the
    PR's changed files;
  - `What's new: in <repo>#<number>` — when the entry is committed in another
    GrooveShop repository;
  - `What's new: none` — for internal or non-user-facing changes.
  The line is exactly one of these, with nothing after it (a typographic
  apostrophe is read as `'`); a `What's new:` line in another shape is
  reported as malformed. A PR that adds several entries declares one of them.
  Other PR titles (`docs:`, `chore:`, `ci:`, `refactor:`, `test:`, etc.) pass
  without a declaration.
- **Reusable workflow**: `.github/workflows/whats-new-check.yml`
  (`workflow_call`). It checks out the caller repository plus this repository's
  `scripts/` and `whats-new/` at the ref the workflow was called with, runs
  `scripts/whats_new_check.py --check-prs`, and on `pull_request` events runs
  `scripts/whats_new_declaration.py` with the PR title, body, and changed files.
  This repository calls it from `.github/workflows/whats-new.yml` on every pull
  request (`opened`, `edited`, `synchronize`, `reopened`) and push to `main`.
  Other GrooveShop repositories call it pinned by commit SHA:

  ```yaml
  permissions:
    contents: read
    pull-requests: read

  jobs:
    whats-new:
      uses: vasilistotskas/grooveshop-django-api/.github/workflows/whats-new-check.yml@<commit-sha>
  ```

- **CodeRabbit review instructions**: `.coderabbit.yaml` configures
  `reviews.path_instructions` for `whats-new/**` to review bilingual parity,
  natural Greek for shop owners, exact UI labels, glossary compliance, length
  and plain-text limits, and `audience`/`feature`/`area` accuracy.

## Admin surface

- Source: `src/admin/whats_new.py` (`AdminWhatsNewMixin`, `WhatsNewView`),
  mixed into both `MyAdminSite` (`src/admin/admin.py`) and
  `PlatformAdminSite` (`src/admin/platform_site.py`).
- Templates: `src/core/templates/admin/base_site.html` (`nav-global-side`
  header button and unread badge) and `src/core/templates/admin/whats_new.html`.
- Header button: rendered in both the store admin and the platform control
  plane with the unread count badge shown only while `whats_new_unread > 0`.
  `AdminWhatsNewMixin.each_context` computes `unread_count(request)` in one
  query and skips it on popups (`_popup`) and for callers without admin
  access.
- Page (`/admin/whats-new/`, `/en/admin/whats-new/`): mounted behind
  `admin_view` (`admin:whats-new` and `platform_admin:whats-new`) with two
  tabs:
  - **What's new**: unread visible entries (`published_at > whats_new_seen_at`),
    grouped by `Area` in sidebar order, with a `Kind` badge, title, body, and
    a "Read the guide" link (`DOCS_URL` + `/el` when the reader's active
    language is `el` + `guide`, omitted when `DOCS_URL` or `guide` is
    empty).
  - **Changelog**: every visible entry, newest first, grouped by localised
    month and year.
- Reader language: text and guide links follow the reader's active admin
  language (via django-parler translations), never the store's
  `available_locales`.
- Watermark update: opening the page reads the unread entries first, then
  advances only the caller's own `UserAccount.whats_new_seen_at` to the newest
  `published_at` read (skipped when nothing newer was read) in a single
  public-schema `UPDATE`.

## Editor summary endpoint

- Path: `GET /api/v1/whats-new/summary` (operation ID `getWhatsNewSummary`,
  documented in `schema.yml`).
- Source: `src/releases/views.py` (`WhatsNewSummaryView`,
  `WhatsNewSummarySerializer`), mounted in the tenant URLconf
  (`src/urls/__init__.py`, `_storefront_i18n_patterns`).
- Response: `{unread: int, url: str}` where `unread` is
  `unread_count(request)` and `url` is the absolute URL of the store admin's
  What's New page on the store's API host (`get_tenant_api_base_url()`).
- Auth & permissions: uses `STAFF_AUTHENTICATION` (`src/builder/views/base.py`)
  and `[AgentBuilderAccess, StoreStaffModelPermissions]` over
  `BuilderDocument`, matching the builder's staff endpoints.
  `src/tenant/api_tokens.py` (`BUILDER_SESSION_EXTRA_ROUTES`) admits
  `StaffTokenScope.BUILDER` tokens on this route so the storefront editor can
  read the badge count with its builder session token.
