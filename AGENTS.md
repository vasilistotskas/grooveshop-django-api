# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, Antigravity, OpenCode) working in this repository.

## Project Overview

GrooveShop Django API: a headless, multi-tenant e-commerce API built with Django 6 and Django REST Framework. It
is served as ASGI only, with WebSocket notifications through Django Channels. Each store is a django-tenants
schema resolved from the request host. It uses PostgreSQL 18, Redis, Celery on RabbitMQ and Meilisearch.
Python 3.15, managed with uv.

## Common Commands

```bash
uv sync --locked --all-extras --dev                  # install (uv, not pip)
uv run pytest                                        # all tests, in parallel
uv run pytest tests/unit/path/to/test_file.py::test_name
uv run pytest --cov=src --cov-report=term --cov-report=html --cov-config=pyproject.toml -n0

uv run ruff check --fix                              # lint
uv run ruff format
uv run ty check                                      # run before commit: pre-commit does not
PYTHONPATH=src uv run lint-imports                   # import contracts between apps
uv run pre-commit run --all-files

uv run python manage.py makemigrations
uv run python manage.py migrate
uv run python manage.py seed_all
PYTHONPATH=src uv run uvicorn asgi:application --reload   # dev server: HTTP and WebSocket
```

- `manage.py runserver` is not the dev server: it serves no WebSocket.
- The admin's stylesheet is not committed: `npm ci && npm run build` (`npm run dev` rebuilds on change). A page
  that links it fails without it. The Docker stack and the image build it.
- `docker compose up -d --build` runs the full stack.

**OpenAPI schema** (the storefront's types come from it):

```bash
uv run python manage.py compilemessages              # first, or the diff shows Greek/English prose churn
uv run python manage.py spectacular --color --file schema.yml
```

The output is the same on every machine except the language of descriptions.

**Translations:**

```bash
uv run python manage.py makemessages -l el -l en
```

- It writes the canonical form that `tests/unit/test_locale_catalogue.py` enforces, so parallel pull requests
  merge cleanly. Never hand-append to a `.po`, and rerun it after saving in Rosetta, which unsorts the file.
- Give each new English entry `msgstr = msgid` and drop its fuzzy flag, or
  `tests/unit/test_english_catalogue.py` fails. Run both tests after every `makemessages`.

**Meilisearch** (each takes `--all-tenants` or `--tenant <schema>`):

```bash
uv run python manage.py meilisearch_sync_all_indexes --all-tenants
uv run python manage.py meilisearch_sync_index product.ProductTranslation --all-tenants
```

## Architecture

[`docs/app-map.md`](docs/app-map.md) has the layout, the settings, URL and ASGI modules, and every app: what it
owns, its entry points and the doc to read before you change it. **Read the entry of the app you are about to
touch.**

- Every app, `src/settings/`, `src/urls/` and `asgi` are in `src/`, which is on the Python path. So an import names
  the app, never `src` (`from order.checkout.service import ...`). A command other than `manage.py`, `gunicorn`,
  pytest or the images needs `PYTHONPATH=src`.
- `SRC_DIR` is `src/`, for what Django loads from source. `BASE_DIR` is the repository root (`/home/app` in the
  image), for `.env`, `pyproject.toml` and what is written at run time.
- `SHARED_APPS` live in the `public` schema, `TENANT_APPS` in every store's schema, and `user`, `emails` and
  `admin` are in both (`src/settings/application.py`). The list decides which host can serve an app.
- **`tenant/` is the control plane.** Read a per-tenant field through `tenant.membership.bound_tenant()`, never
  `connection.tenant`, which under `schema_context` is a `FakeTenant` with no fields. Per-tenant credentials come
  from `src/tenant/credentials.py`, with no platform-wide fallback for money or secrets
  (`docs/secret-encryption.md`).
- A module becomes a package at about 500 lines. No module is over 1,000 lines unless its docstring says why
  in a `One unit:` paragraph (`tests/unit/test_module_size.py`).
- Tasks live in the app's `tasks`, receivers in its `signals`, connected from `AppConfig.ready()`.
- Imports between apps follow the contracts in `pyproject.toml`. No contract has an `ignore_imports`: fix the
  import that breaks one.

### Imports

- **Imports go at the top of the module** (ruff `PLC0415`). A function-local import is not the answer to a
  cycle: fix the import direction. Where a cycle bites only while modules import, or a heavy SDK should load on
  first use, write `lazy import` or `lazy from` at module level.
- An unaliased `lazy import a.b` resolves only `a`: write `lazy import a.b as b` or `lazy from a import b`.
- A type-only import is a module-level `lazy from`, never `if TYPE_CHECKING:` (ruff `TID251`).
- The one `PLC0415` ignore is `src/*/apps.py`, for imports inside `AppConfig.ready()`. Never add another, or a
  `# noqa: PLC0415`.
- **Patch a name where it is looked up**, not where it is defined. Three guards check this: see "Patching" in
  [`docs/testing.md`](docs/testing.md).

### Core Base Classes and Patterns

- ViewSets inherit `BaseModelViewSet` (`src/core/api/views.py`), mapping each action to an `ActionConfig`.
- Shared abstract models are in `src/core/models.py`.
- **`request.user.is_staff` is never an authorization signal on its own**: on a store it is a customer row. Store
  staff checks go through `tenant.membership.is_store_staff` or `StoreStaffModelPermissions`. On a store a
  platform identity signs in only on a `staff_only` view or an action named in `staff_actions`
  ([`docs/api-staff-identity.md`](docs/api-staff-identity.md)).
- Read [`docs/core-patterns.md`](docs/core-patterns.md) before you write a model, viewset, filter, permission or
  admin page (managers, pagination, translation validation, custom fields, admin actions).

### API Conventions

- Endpoints are under `api/v1/`. Bodies are **camelCase** on the wire.
- Authentication: Knox tokens (`Bearer`, 7 days, refreshed after 1), django-allauth (Google, Facebook, MFA,
  passkeys) and Django sessions.
- `DEFAULT_PERMISSION_CLASSES` is `IsAuthenticatedOrReadOnly`. An endpoint with anonymous writes sets
  `permission_classes = [AllowAny]`, never an empty list, or a permission of ours that sets
  `admits_anonymous = True` ([core patterns](docs/core-patterns.md#anonymous-access-in-the-openapi-document)).
- Separate List, Detail and Write serializers per model. Pages are 12 items, 100 at most.
- Payments: Viva Wallet (primary), Stripe through dj-stripe, and cash on delivery.
- Docs at `/api/v1/schema/swagger-ui` and `/redoc`. Health at `/api/v1/health` (database, Redis, Celery).

### Domain Patterns

The per-area rules (orders, shipping, pricing, emails, settings, builder, uploads, rich text, search, errors)
are in `.claude/rules/domain-patterns.md`, which loads when Claude touches a Python file or a template. Read it
yourself before you design a change from other files.

### WebSocket / Real-time

- ASGI routing is in `src/asgi/__init__.py`. `ws/notifications/` goes to `NotificationConsumer`.
- The socket authenticates only by a single-use `?ticket=`, consumed from Redis (`src/core/tickets.py`,
  `src/core/middleware/channels.py`). Knox tokens and cookies are rejected.
- Groups are `tenant_{schema}_user_{id}` (`src/notification/groups.py`). Socket identities are store customers,
  so there is no staff group.
- CORS admits the static `CORS_ALLOWED_ORIGINS` (platform) and, through `tenant.signals.allow_tenant_origin`, the
  current store's own domains. Never set `CORS_ALLOW_ALL_ORIGINS`.

### Celery

The app is configured in `src/core/celery.py`. Tasks use `MonitoredTask` (`src/core/monitored_task.py`), which logs
success and failure.

- **Retries are per task.** Each decorator sets `autoretry_for`, `retry_backoff`, `retry_jitter` and its own
  `max_retries`. `autoretry_for` names a transient set from `src/core/retry.py`, never `Exception`
  (`tests/unit/core/test_celery_tasks_do_not_retry_everything.py`). `MonitoredTask.retry` also stops on an SMTP
  5xx or an HTTP 4xx.
- **Queue a task that follows a change with `tenant.celery.dispatch_on_commit`.** It pins the store, and a publish
  that cannot reach the broker is kept and sent again. The task can run more than once, so key a non-idempotent
  effect on the task id or claim a state; never check and then act. Read
  [`docs/deferred-dispatch.md`](docs/deferred-dispatch.md).
- **The schedule is code:** change `CELERY_BEAT_SCHEDULE` and deploy ([`docs/scheduler.md`](docs/scheduler.md)).
- Only failures and retries are stored, in the `public` schema. "Did it run?" is `PeriodicTask.last_run_at`. A `chord()` or
  `group()` needs `ignore_result=False` ([`docs/celery-results.md`](docs/celery-results.md)).
- `DATABASE_BACKUPS_ENABLED` (env, default on) keeps the nightly dump in the schedule. Staging turns it off
  ([`docs/staging-anonymise.md`](docs/staging-anonymise.md)).

**Data retention.**

- A sweep deletes through `core.retention.delete_in_batches`, which re-reads each batch under row locks, so a row
  that stopped being stale is kept.
- Per-store tables fan out with `tenant.tasks.fanout_purge_*` and `include_suspended=True`.
- A model whose `HistoricalRecords` has `excluded_fields` and that a bookkeeping task saves uses
  `core.history.ChangeOnlyHistoricalRecords`, or every poll writes a history row.
- The periods and settings are in `grooveshop-docs/src/dev/operations/data-retention.md`. The contact sweeps
  are in `src/contact/tasks.py`, the form-answer sweep in `src/forms/tasks.py`.

### Factories and tests

- Every factory names its model as a type argument (`CustomDjangoModelFactory[Product]` or
  `ModelFactory[Product]`, from `src/devtools/factories.py`). A `TranslatedFields` translation model has no class,
  so its factory names `TranslatedFieldsModel` (`tests/unit/devtools/test_factories_are_typed.py`). Factories
  create translations for both languages.
- Tests are in `tests/` and the multi-tenant lane `tests_mt/` (`uv run pytest tests_mt -n 0`). Both need their own
  database server: `docker compose -f infra.compose.yml up -d --wait test_db`. A second parallel run needs its
  own `DB_NAME`.
- Read [`docs/testing.md`](docs/testing.md) before you write a test that commits or touches seeds, settings or the
  cache, and before you change `tests/settings.py` or a `conftest.py`.
- Before you push, run the static gates and the tests of what you touched. Run the full suite only for a wide
  change (settings, a `conftest.py`, a shared base class, moved code) or when CI is unavailable.

### Docker

- `infra.compose.yml`: PostgreSQL (`db` on 5432 for development, `test_db` on 5433 for tests only), Redis,
  RabbitMQ, Meilisearch and tools. `app.compose.yml`: the app services. `docker-compose.yml` combines them.
- `app.compose.yml` mounts your working tree, so `--reload` sees edits. The virtualenv is at `/opt/venv`, so the
  host's `.venv` cannot shadow it.
- **Rebuild every app service together:**
  `docker compose build backend backend-init celery_worker celery_beat celery_flower`. A half-rebuilt stack
  fails like a permissions bug.
- `Dockerfile` is the production image, `dev.Dockerfile` the development one.
- If the container ignores a change, check it runs your code (`docker compose exec backend grep <text> <file>`)
  before you debug it.

### Migrations: the release still serving reads the new schema

The PreSync hook migrates before the new image rolls, so the previous release queries the new schema. **A
migration may only add.** Removing, renaming or tightening ships in two releases: release N takes it out of
Django's state (every column the new code stops writing gets a `db_default` or `null=True`), and release N+1,
once N runs in production, drops it with `contract_of`. A new NOT NULL column needs `db_default`, and a
constraint on an existing table is a contract too. `manage.py migration_preflight` enforces this in CI and
PreSync, and `accepted_downtime` on a migration is the reported escape hatch. Read [`docs/migrations.md`](docs/migrations.md)
before you write a migration.

### API fields follow the same rule, storefront first

The storefront answers 422 to a response its generated Zod schemas reject. So **removing, renaming or
loosening a response field (optional, nullable, a new enum value) breaks the live storefront.**

1. A storefront release that no longer requires it reaches production.
2. Then the Django release changes it.

CI checks that `schema.yml` matches the code; regenerate it with `spectacular`. The `API contract` workflow and
the infrastructure deploy gate refuse a pair with no safe order, so split such a change. An accepted break is a
dated line in `api-contract/ignore.txt`. Read [`api-contract/README.md`](api-contract/README.md) before you
change the shape of a response.

### CI/CD

`ci.yml` runs on pull requests and pushes to `main`. **CI Gate** and **API contract** are the required checks.
Nothing untested is released, and nothing is released while `main` is red. Jobs, test skipping and release rules: [`docs/ci.md`](docs/ci.md).

## Code Style

- Ruff, line length 80. At most 6 positional arguments (`PLR0917`; keyword-only ones do not count; tests are
  exempt). Migrations are not linted.
- `ty` is the type checker (`[tool.ty]`). The edit hook reports per file and never blocks, so run
  `uv run ty check`. Stubs for untyped or wrongly typed dependencies are in `typings/`; read
  [`.claude/rules/typing-stubs.md`](.claude/rules/typing-stubs.md) before you change one.
- A string foreign-key target needs an explicit annotation, and so does a translated field read on its model
  (nullable where the column is).
- **Moving a Celery task** keeps its name with `name="<the name it has today>"`: queued messages, the schedule and
  `DeferredDispatch` rows address it by that string
  (`tests/unit/core/test_celery_task_names_are_locked.py`).
- A doc, rule or skill that names a moved file changes in the same pull request
  (`tests/unit/test_doc_references.py`).
- Semantic release: `feat` is a minor; `fix`, `perf` and `refactor` are patches.

## What's new entries

A change store staff will notice ships a `whats-new/<slug>.yaml` entry. Every `feat`, `fix` and `perf` pull request
has one line in its body, checked by CI: `What's new: whats-new/<slug>.yaml`,
`What's new: in <repo>#<n>` or `What's new: none`. Format and pipeline: `docs/whats-new.md`.

## MCP servers

No `.mcp.json` is committed. Context7 is configured at user scope, with your own key from the environment:

```bash
claude mcp add-json --scope user context7 '{"type":"http","url":"https://mcp.context7.com/mcp","headers":{"Authorization":"Bearer ${CONTEXT7_API_KEY}"}}'
```

A project entry of the same name would override it. IDE bridges, local tools, personal tokens and paths under
your home also go in user scope, since a committed entry fails for everyone else:

```bash
claude mcp add --scope user --transport http pycharm "http://127.0.0.1:<port>/stream"
```
