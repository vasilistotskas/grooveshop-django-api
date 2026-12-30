# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, Antigravity, OpenCode) working in this repository.

## Project Overview

GrooveShop Django API — a headless, multi-tenant e-commerce API built with Django 6 and Django REST Framework. Served as ASGI only (Gunicorn managing Uvicorn workers in production, Uvicorn `--reload` locally) with WebSocket notifications via Django Channels. Each store is a django-tenants schema resolved from the request host. Uses PostgreSQL 18, Redis, Celery (RabbitMQ broker), and Meilisearch. Python 3.15, managed with uv.

## Common Commands

```bash
# Install dependencies (uses uv, not pip)
uv sync --locked --all-extras --dev

# Run all tests (parallel by default via -n auto in addopts)
uv run pytest

# Run a single test file
uv run pytest tests/unit/path/to/test_file.py

# Run a single test function
uv run pytest tests/unit/path/to/test_file.py::test_function_name

# Run tests with coverage (must disable parallel with -n0)
uv run pytest --cov=src --cov-report=term --cov-report=html --cov-config=pyproject.toml -n0

# Lint and format
uv run ruff check --fix
uv run ruff format

# Type check (required before commit; not covered by pre-commit)
uv run ty check

# Import contracts between apps ([tool.importlinter] in pyproject.toml).
# No contract has an ignore_imports: fix an import that breaks one (#975).
# lint-imports puts only the working directory on the path, hence PYTHONPATH.
PYTHONPATH=src uv run lint-imports

# Run all pre-commit hooks
uv run pre-commit run --all-files

# Django management
uv run python manage.py makemigrations
uv run python manage.py migrate
PYTHONPATH=src uv run uvicorn asgi:application --reload   # dev server: HTTP + WebSocket, serves /static and /media in DEBUG
# `manage.py runserver` is not the dev server: it serves plain HTTP through
# Django's default WSGI handler but no WebSocket (ws/notifications/)
uv run python manage.py seed_all

# Generate OpenAPI schema (used by Nuxt frontend for types). The output is
# the same on every machine (nothing in it comes from .env); the one thing
# that varies is the language of descriptions, so compile the catalogues first
# (`manage.py compilemessages`) or the diff shows Greek/English prose churn.
uv run python manage.py spectacular --color --file schema.yml

# Translations: extract new messages into the Greek and English catalogues.
# The command writes the canonical form (sorted, no #: locations, pinned
# header) that tests/unit/test_locale_catalogue.py enforces, so parallel PRs
# adding different messages merge cleanly. Never hand-append to a .po, and
# rerun this after saving in Rosetta (it rewrites the file unsorted).
uv run python manage.py makemessages -l el -l en
# It leaves each NEW English entry empty or fuzzy: give it msgstr = msgid and
# drop the fuzzy flag, or tests/unit/test_english_catalogue.py fails.
# Run that file with test_locale_catalogue.py after every makemessages.

# Meilisearch index management
uv run python manage.py meilisearch_sync_all_indexes
uv run python manage.py meilisearch_sync_index product.ProductTranslation

# The admin's stylesheet (src/static/css/, built from tailwind/input.css and
# the classes in src/). In no checkout: git ignores it, the image and the
# Docker stack build it. The command itself is in package.json only. Without
# the file a page that links it fails and says so (core.static_files).
npm ci
npm run build   # `npm run dev` rebuilds on every change

# Docker (full stack)
docker compose up -d --build
```

## Architecture

### Settings

The `src/settings/` package (not inside any app): one module per concern (`env`, `application`, `auth`, `i18n`, `api`, `cache`, `websocket`, `celery`, `schedule`, `security`, `database`, `search`, `store_settings`, `email`, `admin`, `storage`, `logging`, `integrations`, `domain`), which `src/settings/__init__.py` star-imports in the order the settings are evaluated in; a module that needs an earlier value imports it by name from the module that defines it. `SRC_DIR` is `src/`, for what Django loads from the source (`src/core/templates`, `src/locale`, `src/locale_vendor`, `src/static`); `BASE_DIR` is the repository root (`/home/app` in the image), for `.env`, `pyproject.toml` and what is written at run time (`logs`, `backups`, `mediafiles`, `staticfiles`). Uses `SYSTEM_ENV` env var (`dev`, `ci`, `staging`, `production`) for environment-specific behavior. All config via `.env` file loaded with python-dotenv. The `DJANGO_SETTINGS_MODULE` is just `"settings"`.

### Django Apps

Every app, the settings package (`src/settings/`), the root URL conf (`src/urls/`) and the `asgi` package live in `src/`, and `src/` is on the Python path, so an import names the app and never `src` (`from order.checkout.service import ...`, `DJANGO_SETTINGS_MODULE=settings`, `celery -A core`, `asgi:application`). A file is named by its path (`src/order/checkout/service.py`), a module by its dotted name (`order.checkout.service`). What puts `src/` on the path: `manage.py` and `gunicorn.conf.py` add it themselves, pytest reads `pythonpath` in `pyproject.toml`, and both images set `PYTHONPATH`. Any other command run on a checkout needs `PYTHONPATH=src` (`lint-imports`, `uvicorn`, `celery`). The repository root keeps the entry points, the tooling and its configuration, `tests/`, `tests_mt/`, `docs/`, and the folders written at run time.

**The apps are listed in [`docs/app-map.md`](docs/app-map.md)**: what each owns, its entry points, and the doc to read before changing it. Read the entry of the app you are about to touch. What to know before that:

- **Two app lists** (`src/settings/application.py`): `SHARED_APPS` live in the `public` schema (`core`, `tenant`, `scheduler`, `country`, `region`, `devtools`), `TENANT_APPS` in every store's schema (the domain apps), and `user`, `emails` and `admin` are in both. The list decides which host can serve an app.
- **`core/`** is shared infrastructure (base views, serializers, permissions, middleware, filters, caching, the Celery app); `src/urls/__init__.py` is the root URL conf that mounts every app under `api/v1/`.
- **`tenant/`** is the control plane. Read a per-tenant field through `tenant.membership.bound_tenant()`, never `connection.tenant`: under `schema_context` that is a bare `FakeTenant` with no fields, and `bound_tenant` returns the real row. Per-tenant credentials come from `src/tenant/credentials.py`, with no platform-wide fallback for money or secrets (`docs/secret-encryption.md`).
- **Layout conventions**: a module becomes a package at about 500 lines, and no module (source or test; generated migrations aside) is over 1,000 unless its docstring says why it is one unit in a paragraph starting `One unit:` (`tests/unit/test_module_size.py`); tasks live in the app's `tasks`, receivers in its `signals`, connected from `AppConfig.ready()`; imports between apps follow the contracts in `pyproject.toml` (`PYTHONPATH=src uv run lint-imports`).
- **Imports go at the top of the module** (ruff `PLC0415`, django#595). A function-local import is not the house pattern: fix the import direction instead, and where a cycle bites only while the modules import, or a heavy SDK should load on first use, write a PEP 810 `lazy import` / `lazy from` at module level (an unaliased `lazy import a.b` resolves only `a`: write `lazy import a.b as b` or `lazy from a import b`). A type-only import is a module-level `lazy from` too, never an `if TYPE_CHECKING:` block (ruff `TID251` bans `typing.TYPE_CHECKING`). The imports inside `AppConfig.ready()` stay there, for good (`src/*/apps.py` keeps its `PLC0415` ignore). That is the only `PLC0415` ignore: never add another, and never a `# noqa: PLC0415`. Patch a name where it is looked up, not where it is defined, or import the module in the consumer: three guards in `tests/` hold this, see "Patching" in [`docs/testing.md`](docs/testing.md).

### Core Base Classes and Patterns

- ViewSets inherit `BaseModelViewSet` (`src/core/api/views.py`), mapping each action to an `ActionConfig` (per-action request/response serializers and OpenAPI metadata).
- Shared abstract models live in `src/core/models.py` (`TimeStampMixinModel`, `UUIDModel`, `SeoTranslationModel`, `SortableModel`, `PublishableModel`, `MetaDataModel`, `SoftDeleteModel`).
- Permissions (`src/core/api/permissions.py`): `request.user.is_staff` is never an authorization signal on its own: on a tenant-schema row it is customer residue. Store staff checks go through `tenant.membership.is_store_staff` / `StoreStaffModelPermissions`; the platform API's `IsPlatformOperator` (`src/tenant/views.py`) accepts `is_staff` only with `is_superuser` and a platform staff session. On a store a platform identity is signed in only on a staff surface: a view with a `staff_only` permission class, or an action the view names in `staff_actions`; elsewhere it is a visitor, `IsOwnerOrAdmin` or not ([`docs/api-staff-identity.md`](docs/api-staff-identity.md)).
- Full reference (managers, filters, pagination, translation validation, custom fields, Unfold admin action rules): [`docs/core-patterns.md`](docs/core-patterns.md).

### API Conventions

- All API endpoints are under `api/v1/` with DRF ViewSets
- Request/response bodies use **camelCase** (auto-converted from snake_case via `djangorestframework-camel-case`)
- Authentication: Knox token auth (`Bearer` prefix, 7-day TTL, auto-refresh after 1 day) + Django Allauth (account management, social providers: Google/Facebook, MFA/WebAuthn/Passkeys) + Django session auth
- `DEFAULT_PERMISSION_CLASSES` is `IsAuthenticatedOrReadOnly`. Any endpoint that requires anonymous POST access (e.g. guest checkout) must explicitly set `permission_classes = [AllowAny]`, never an empty list: drf-spectacular lists the no-sign-in alternative (`{}`) in an operation's `security` only for `AllowAny`, plus any class that sets `admits_anonymous = True` (`core.api.schema.AutoSchema.get_auth`; `tests/integration/core/test_public_endpoints_documented.py`).
- Payments: Viva Wallet (primary) and Stripe via dj-stripe (secondary), plus cash on delivery; per-tenant credentials via `src/tenant/credentials.py`
- Default pagination: 12 items per page, max 100
- OpenAPI docs at `/api/v1/schema/swagger-ui` and `/api/v1/schema/redoc`
- Health check at `/api/v1/health` (checks DB, Redis, Celery)
- Serializer tiering: separate List/Detail/Write serializers per model

### Domain Patterns

The per-domain guides (orders, shipping, pricing, emails, store settings and
features, builder, uploads, rich text, search, client IP, the error contract) live
in `.claude/rules/domain-patterns.md`, which loads when Claude touches a Python
file or a template. Read it directly before designing a change from outside those
files.

### WebSocket / Real-time

ASGI routing in `src/asgi/__init__.py` with Channels `ProtocolTypeRouter`:
- HTTP: Django ASGI. CORS is django-cors-headers only: the static `CORS_ALLOWED_ORIGINS` holds the platform origins and `tenant.signals.allow_tenant_origin` admits the current tenant's own domains (the same rule as `TenantCsrfMiddleware`); never set `CORS_ALLOW_ALL_ORIGINS`
- WebSocket: `ws/notifications/` → `NotificationConsumer`
- Auth via `TokenAuthMiddleware` — a single-use `?ticket=<token>` minted by the API and consumed atomically from Redis (`src/core/tickets.py`, spent in `src/core/middleware/channels.py`); Knox tokens and session cookies are not accepted on the socket
- Groups: `tenant_{schema}_user_{id}` per user (`src/notification/groups.py`); WebSocket identities are tenant-schema customers, so there is no staff group on the socket

### Celery

App configured in `src/core/celery.py`. Base task class: `MonitoredTask` in `src/core/monitored_task.py` (logs success/failure). Retry policy is per task, never global: Celery has no setting for `autoretry_for`, backoff or `max_retries`, so each decorator sets `autoretry_for`, `retry_backoff`, `retry_jitter` and its own `max_retries` (2 to 5; Celery defaults to 3). `autoretry_for` names a transient set from `src/core/retry.py` (`TRANSIENT_ERRORS`, `MAIL_TRANSIENT_ERRORS`, `SEARCH_TRANSIENT_ERRORS`, `TRANSIENT_HTTP_ERRORS`), never `Exception`: a deterministic failure retried only repeats itself. `MonitoredTask.retry` also stops at once on an SMTP 5xx or an HTTP 4xx, which no class can express. `tests/unit/core/test_celery_tasks_do_not_retry_everything.py` fails for any registered task whose `autoretry_for` contains `Exception`.

Tasks are split by domain:
- `src/core/tasks.py` — the database dump and old-backup cleanup, cache clearing, session and history cleanup, the weekly sweep of uploaded files nothing uses (`docs/unreferenced-files.md`)
- `src/tenant/tasks.py` — the per-store fan-outs (a carrier's own, and the videos', are in their app's `tasks.py`, under their `tenant.tasks.fanout_*` names), deferred dispatch, and the platform's health monitor and scheduled backup, which alert the operators (`src/tenant/emails.py`)
- `src/cart/tasks.py` — abandoned and old guest cart cleanup, and the purge of checkout visits no reminder can follow
- `src/user/tasks.py` — account and allauth emails, data export, the inactive-user re-engagement email
- `src/meili/tasks.py` — document indexing and the daily index sync
- `src/product/tasks.py` — price drop notifications, price-record reconciliation (`reevaluate_price_episodes`), the catalogue file exports and imports and their cleanup (`docs/catalogue-files.md`)
- `src/search/tasks.py` — search analytics
- `src/blog/tasks.py` — comment liked notifications
- `src/videos/tasks.py` — what is known of the YouTube videos the store's texts embed (`docs/youtube-videos.md`)
- `src/loyalty/tasks.py` — loyalty point award/expiry tasks (all use `MonitoredTask` base class)
- `src/contact/tasks.py` — notification emails, attachment scanning, and the retention sweeps: `purge_expired_attachment_files` (bytes, `CONTACT_ATTACHMENTS_RETENTION_DAYS`) and `purge_expired_contact_records` (deletes enquiries, their files, and feedback older than the per-store `CONTACT_RETENTION_DAYS`, default 365, `0` keeps). Both run per tenant through `tenant.tasks.fanout_*` with `include_suspended=True`
- `src/forms/tasks.py` — the email about an answer to a form of a page, and the retention sweep `purge_expired_form_answers` (the store's `FORM_ANSWERS_RETENTION_DAYS`, default 365, `0` keeps)

**Queueing after a commit.** Queue a task that follows a change with `tenant.celery.dispatch_on_commit` (schema pinned at the call). A publish that fails because the broker is unreachable never reaches the caller: it is logged at ERROR and kept as a `tenant.DeferredDispatch` that `redispatch_deferred_tasks` publishes again; a task whose work is the state of a row also gets a sweep over that state (`contact.tasks.rescan_pending_attachments`). A task queued this way can run more than once (the failed publish's message and the sweep's copy, a redelivery, a retry), and every copy carries the task id the helper chose: key a non-idempotent effect on it or claim a state, never check and then act. See [`docs/deferred-dispatch.md`](docs/deferred-dispatch.md).

**Data retention.** Every sweep deletes through `core.retention.delete_in_batches` (batch size `RETENTION_PURGE_BATCH_SIZE`; each batch is read with the sweep's filters under row locks and deleted in the same transaction, so a row that stopped being stale is kept) and per-store tables fan out through `tenant.tasks.fanout_purge_*` with `include_suspended=True`, which reaches every store, suspended ones included (`Tenant.objects.stores()`; a fan-out without it reaches `Tenant.objects.active()`). A model whose `HistoricalRecords` sets `excluded_fields` and is saved by a bookkeeping task uses `core.history.ChangeOnlyHistoricalRecords`, or every poll tick writes a history row. The full table (what, how long, which setting) is `grooveshop-docs/src/dev/operations/data-retention.md`.

**The schedule is code (`src/scheduler/`).** See [`docs/scheduler.md`](docs/scheduler.md). `CELERY_BEAT_SCHEDULE` is the whole schedule, and `scheduler.beat.CodeOwnedScheduler`, a `celery.beat.Scheduler` subclass, reads it. A `scheduler.PeriodicTask` row holds only state (enabled, last run, run count), and beat deletes any row the settings do not declare when it starts, so removing an entry needs no migration. The platform admin reads the schedule, switches an entry off or on and runs one by hand; to change when a job runs, change the settings and deploy.

**Nightly dump switch.** `DATABASE_BACKUPS_ENABLED` (env, default `True`) keeps
`scheduled-database-backup` and `cleanup-old-backups` in the beat schedule;
staging sets it `False`. See `docs/staging-anonymise.md`.

**Only task FAILURES are stored** (`CELERY_TASK_IGNORE_RESULT`), in the public schema's `django_celery_results`, tagged with the store by `core.result_backend.TenantDatabaseBackend`, which also deletes a task's `RETRY` row once it succeeds on a later attempt. A `chord()`/`group()` needs `ignore_result=False` on that task; "did it run?" is `PeriodicTask.last_run_at`, never that table. Detail: [`docs/celery-results.md`](docs/celery-results.md).

### Factory / Test Data Pattern

Every model factory names the model it builds as a type argument, so `ty` reads `ProductFactory()` as a `Product`: `CustomDjangoModelFactory[Product]` or, where none of its features are needed, `ModelFactory[Product]`, both from `src/devtools/factories.py`. A translation model declared through `TranslatedFields(...)` has no class `ty` can see: its factory names `TranslatedFieldsModel`. `tests/unit/devtools/test_factories_are_typed.py` fails for a factory that skips this. Key features of `CustomDjangoModelFactory`:
- `auto_translations` flag for parler models
- `unique_model_fields` list for collision-free field generation
- `@factory.post_generation` for related objects (images, reviews, translations, cart items)
- `get_or_create_instance()` in `src/tag/factories/tagged_item.py`, its only caller, for dynamic model/factory resolution
- `UserNameGenerator` in `src/user/generators.py` generates `{Adjective}{Noun}#{hash}` usernames from email

### Test Configuration

Tests in `tests/` (`unit/`, `integration/`, `utils/`) and the multi-tenant lane `tests_mt/` (run it with `uv run pytest tests_mt -n 0`). Both run on their own database server, whatever `.env` says: `docker compose -f infra.compose.yml up -d --wait test_db`. A second parallel run beside a full one needs its own `DB_NAME`. Read [`docs/testing.md`](docs/testing.md) before writing a test that commits, touches seeds, settings or the cache, or before changing `tests/settings.py` / a `conftest.py`.

**What to run before pushing.** A small PR runs the static gates (`ruff`, `ty check`, `lint-imports`) and the tests of what it touched; CI runs the full suite. Run the full suite locally only for a wide change (settings, a `conftest.py`, a shared base class, moved code) or when CI is unavailable.

### Infrastructure (Docker)

- `infra.compose.yml` — PostgreSQL 18 (`db` on 5432 for development, `test_db` on 5433 for the test suites only), Redis, RabbitMQ, Meilisearch, pgAdmin, RedisInsight
- `app.compose.yml` — styles (builds the admin's stylesheet), backend-init (migrations), backend, celery_worker, celery_beat, celery_flower
- `docker-compose.yml` — Combines both on `grooveshop-backbone` bridge network
- `Dockerfile` — Multi-stage Alpine build (uv → tailwind CSS → Python deps → production)
- `dev.Dockerfile` — Debian slim with full dev environment

**The dev stack bind-mounts your working tree.** `app.compose.yml` mounts `.`
over `/home/app`, so Uvicorn's `--reload` watcher sees your edits and
restarts. Two consequences worth knowing:

- **The virtualenv lives at `/opt/venv`, not `/home/app/.venv`**
  (`UV_PROJECT_ENVIRONMENT`), with uv's cache at `/opt/uv-cache`. Both sit
  outside the bind so the host's `.venv` — a *Windows* virtualenv on a Windows
  host — cannot shadow the container's. Anonymous volumes over those paths
  would also work, but compose REUSES anonymous volumes across recreates, so
  the first dependency bump would leave a stale env masking the rebuilt image.
- **Rebuild every app service together**, not just `backend`:
  `docker compose build backend backend-init celery_worker celery_beat celery_flower`.
  They share `dev.Dockerfile`, and a half-rebuilt stack fails in a way that
  reads like a permissions bug (`backend-init` on the old image cannot write
  `/home/app/.cache/uv`, which is now your host checkout).

If the container seems to ignore a change, confirm it is actually running your
code — `docker compose exec backend grep <something> path/to/file.py` — before
debugging the code.

### Migrations: the release still serving reads the new schema

The Argo CD PreSync hook migrates before the new image rolls, so the
previous release keeps querying the migrated schema until its last pod
exits. **A migration may only add.** Anything that removes, renames or
tightens ships in two releases: release N stops using the old shape and
takes it out of state with `SeparateDatabaseAndState` (giving every
column the new code stops writing a `db_default` or `null=True`);
release N+1, once N runs in production, drops it with a `RunSQL` whose
migration declares `contract_of = [("<app>", "<expand migration>")]`.
Every new NOT NULL column on an existing table needs `db_default` — a
plain `default=` is dropped right after `ADD COLUMN`. A constraint on an
existing table is a contract too: it declares `contract_of` a migration of
the release whose writes already obey it.
`manage.py migration_preflight` enforces this in CI and as PreSync step
0, judging from the release that serves (which the PostSync hook's
`manage.py record_serving_migrations` records in every schema) and from
every release whose PreSync hook finished since (`mark_migrations_may_serve`);
`accepted_downtime = "<reason>"` on a migration is the reported escape
hatch. Full rule and the worked SEO example: `docs/migrations.md`.

### API fields follow the same rule, storefront first

The storefront parses every response with Zod schemas generated from
`schema.yml` and answers 422 to anything they reject, so **removing,
renaming or loosening (optional, nullable, new enum value) a response
field breaks the storefront that is live**. Ship it in two steps: a
storefront release that no longer requires the field reaches production,
then the Django release that changes it. On 2026-10-13 the reverse order
took add to cart down on webside for ~8 minutes. Three checks enforce it:
CI's "OpenAPI schema.yml is up to date" step (the committed `schema.yml`
must match the code structurally — regenerate it with
`uv run python manage.py spectacular --file schema.yml`), the
`API contract` workflow (a PR whose `schema.yml` or `allauth-schema.yml`
cannot be live together with the storefront and gateway that production and
staging run NOW fails, so a change with no safe deploy order has to be
split), and the deploy gate in `grooveshop-infrastructure` that refuses a
deploy pairing a Django release with a storefront it breaks. The last two
run the same script and rules, in `api-contract/` (read its README before
touching `schema.yml`'s response shapes): an accepted break is a dated
`until` line in `api-contract/ignore.txt`, added in the PR that makes the
change.

### CI/CD

GitHub Actions (`.github/workflows/ci.yml`) runs on every pull request (docs-only PRs skip code jobs) and on pushes to `main`. **CI Gate** is the one required check in branch protection (alongside `.github/workflows/api-contract.yml` for contract documents), and nothing untested is released — a `main` push skips tests only when its exact tree already passed in its PR, and never releases while `main` is red. See [`docs/ci.md`](docs/ci.md) for the full job list, test-skipping and release-target rules.

## Code Style

- **Line length**: 80 characters
- **Formatter/Linter**: Ruff (`target-version = "py315"`)
- **Type checker**: `ty` (config under `[tool.ty]`). Not in pre-commit — run
  `uv run ty check` yourself before committing; the `.claude` PostToolUse hook
  reports per-file findings as you edit but never blocks. ty types Django
  models from django-stubs (field types, nullability, forward foreign keys).
  A dependency that ships no types gets a partial stub package (PEP 561) in
  `typings/` (`djmoney-stubs` types `MoneyField`, `phonenumber_field-stubs`
  types `PhoneNumberField`, `parler-stubs` types `TranslatedFields`,
  `simple_history-stubs` types `HistoricalRecords`), found through
  `extra-paths`; a string foreign-key target needs an explicit annotation, and
  so does a translated field read on its model (nullable where the column is).
  Such a stub is read instead of the module it names, so the functions of the
  last two take the module's own parameters
  (`tests/unit/test_typing_stubs.py`). Where a dependency's own stubs miss
  what this project adds (the tenant wrapper on `django.db.connection`,
  `UserAccount` as the user model, Celery tasks from `shared_task` and the
  app's `tasks` registry, `CustomCache` as Django's and DRF throttles' cache),
  declare something wrongly or leave out a private member the project uses,
  `typings/` holds a copy of that stub file with only those statements
  changed; `tests/unit/test_typing_stubs.py` fails when a copy and its
  installed original differ in anything else.
- **Max POSITIONAL args**: 6 (`PLR0917` via ruff). Deliberately not
  `PLR0913`, which counts every parameter and so penalises
  keyword-only arguments — the very shape that removes the hazard,
  since a keyword argument cannot be mixed up at a call site.
  Exempt in `tests/`: pytest injects fixtures positionally and
  `@mock.patch` passes each mock as a positional argument.
- Migrations are excluded from linting (`**/migrations/**`)
- **Moving code.** A Celery task that changes module keeps its name with
  `name="<the name it has today>"`: queued messages, the beat schedule and
  `DeferredDispatch` rows address it by that string, and
  `tests/unit/core/test_celery_task_names_are_locked.py` fails otherwise. A
  doc, rule or skill that names a moved file changes in the same PR
  (`tests/unit/test_doc_references.py`).
- Semantic release: `feat` → minor, `fix`/`perf`/`refactor` → patch (a `refactor` moves code that runs in production, so it ships and is verified as its own release)

## What's new entries

A change store staff will notice ships with a `whats-new/<slug>.yaml` entry (Greek and English,
plain words, terms from `whats-new/glossary.yaml`); it reaches the admin only once its release is
live. Every `feat`, `fix` and `perf` pull request declares one line in its body, checked by CI:
`What's new: whats-new/<slug>.yaml`, `What's new: in <repo>#<n>` (the entry lives in the PR of
another repository) or `What's new: none`. Format, checks and pipeline: `docs/whats-new.md`.

## MCP servers

No `.mcp.json` is committed. Context7 is configured once per machine at user
scope, with your own key read from the environment:

```bash
claude mcp add-json --scope user context7 '{"type":"http","url":"https://mcp.context7.com/mcp","headers":{"Authorization":"Bearer ${CONTEXT7_API_KEY}"}}'
```

A project `.mcp.json` entry with the same name would take precedence over that
server, which is why none is committed here.

**IDE bridges belong in user scope, not here.** A JetBrains MCP endpoint is a
machine- and session-specific `http://127.0.0.1:<ephemeral-port>/stream`; a
committed entry fails to connect for everyone else and reports an error on every
session start. Add yours to your own config instead:

```bash
claude mcp add --scope user --transport http pycharm "http://127.0.0.1:<port>/stream"
```

The same applies to anything that points at a local tool, a personal token, or a
path under your home directory.
