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
