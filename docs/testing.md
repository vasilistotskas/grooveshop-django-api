# Test configuration

How the pytest suites are set up, and what that means for a test you write or a run you start. Read it before
you write a test that commits or touches seeds, settings or the cache, and before you change
`tests/settings.py` or a `conftest.py`.

Tests live in `tests/` (`unit/`, `integration/`, `utils/`) and in the multi-tenant lane
`tests_mt/` ([below](#the-multi-tenant-lane)).

## Run the tests

1. Start the test database server. The suites never use the development server.

   ```bash
   docker compose -f infra.compose.yml up -d --wait test_db
   ```

2. Compile the catalogues, once in a fresh checkout and after a change to one. The `.mo` files are not in git,
   and without them a test of a Greek text reads the English one.

   ```bash
   uv run python manage.py compilemessages
   ```

3. Run `uv run pytest` (parallel by default) and `uv run pytest tests_mt -n 0`.

**Before you push** a small PR, run the static gates (`ruff check`, `ruff format`, `ty check`,
`lint-imports`) and the tests of the code you touched. CI runs the full suite ([CI](ci.md)). Run the full suite
locally only for a wide change (settings, a `conftest.py`, a shared base class, moved code) or when CI is
unavailable. Give it its own `DB_NAME` beside any other session.

## The test database server

`test_db` of `infra.compose.yml` (container `grooveshop_test_db`, `127.0.0.1:5433`).

- `tests/settings.py` sets `DB_HOST`, `DB_PORT`, `DB_USER` and `DB_PASSWORD` before `.env` is read, so the values
  in your `.env` never reach a test run. `DB_NAME` still comes from `.env`.
- A variable set for the run wins, which is how CI names its server. A container that loads `.env` through
  `env_file` has those values in its environment, so a run inside it uses the server they name.
- When nothing answers, `tests/db_server.py` stops the run with the command above.

The server does not flush to disk (`fsync`, `synchronous_commit`, `full_page_writes` off) and has no named
volume. After a crash it may not start. The image declares its own volume, which a recreated container keeps,
damage included. Remove both, then start it again. The first run then replays all migrations.

```bash
docker compose -f infra.compose.yml rm -sfv test_db
```

### Two runs at once, and leftover databases

- **A second run beside a full one needs its own `DB_NAME`** (or `-n0`). Otherwise it truncates the other's
  `test_<DB_NAME>_gwN` databases. The cache prefix and `MEDIA_ROOT` follow the database name and the worker, so
  different names keep two sessions apart.
- `--reuse-db` keeps only the databases of the configured `DB_NAME`: the one in `.env`, or the settings default.
  A run under another name drops its databases at the end, so it replays every migration
  (`tests/db_lifecycle.py`).
- A killed run leaves its databases. Many leftovers exhaust the server's shared memory ("No space left on
  device", from "could not resize shared memory segment"). List them, then drop each once nothing is connected:

  ```bash
  docker exec grooveshop_test_db psql -U postgres -Atc "select datname from pg_database where datname like 'test\_%'"
  docker exec grooveshop_test_db dropdb -U postgres --force <name>
  ```

## Settings

`tests/settings.py` holds what must be right before `django.setup()`. `--ds=tests.settings` in `addopts` selects it,
which outranks the `DJANGO_SETTINGS_MODULE` that containers get from `env_file`. pytest-django imports
`conftest.py` only after `django.setup()`, so a setting assigned there is too late for anything an
`AppConfig.ready()` or the cache registry reads.

| It pins | Why |
|---|---|
| `DISABLE_CACHE`, `ENABLE_DEBUG_TOOLBAR`, `APPEND_SLASH`, `DEBUG`, `DATABASE_BACKUPS_ENABLED`, `YOUTUBE_DATA_API_KEY` (empty) | A developer's `.env` cannot make a local run differ from CI |
| `CACHES` to `tests.cache.WorkerScopedCache` | Redis, with `clear()` scoped to the run's `KEY_PREFIX` |
| The `CELERY_RESULT_BACKEND` environment variable | Celery prefers it over the setting |

Every test database session runs without statement or idle timeouts, with `synchronous_commit` off and JIT off
(`tests/db_options.py`).

## What differs from production

- The password hasher is MD5.
- `MEILISEARCH["OFFLINE"]` is on. A test that needs a live engine has the `requires_meilisearch` marker and
  indexes real documents with `tests/utils/meilisearch.py`.
- `CELERY_TASK_ALWAYS_EAGER` with `EAGER_PROPAGATES`: a failing task raises into the test. Eager tasks on two
  threads (a race test) leave Celery's "inside a task" flag set, and an autouse fixture
  (`_task_results_can_be_read`) clears it. Without it a later `.apply().get()` fails with "Never call result.get()
  within a task!".
- `transaction.on_commit` runs at once in non-transactional tests, as in autocommit: an exception propagates
  unless the callback is `robust=True`. A test that means "this failure does not reach the caller" must say so
  (`pytest.raises(Retry)` in the task, a patched `apply_async`).
- `tests/` is a single-store suite: it runs in `public` and makes its own tenants. An autouse fixture
  (`_tests_run_as_one_store`) answers `emails.send`'s "which store is this?" with a stand-in. A test that binds a
  store row (`tests.utils.staff.bind_store_tenant`) keeps that row. A test of `StoreRequired` restores the real
  `bound_tenant` and binds none.
- An eager `TenantTask` runs in the schema it was dispatched in, as in production
  (`tests/unit/tenant/test_tenant_task_binds_its_store.py`).
- `auto_create_schema` is off for the whole suite. `tests.utils.staff.store_tenant` builds a `Tenant` row with no
  schema.

## The database

- **Only the `public` schema is built.** `tests/conftest.py` migrates with `shared=True`, so no test in `tests/`
  has a store schema.
- **Every test starts from the migration-seeded rows** (`tests/migration_seed.py`). `migrate` snapshots every
  non-empty table, and a `transaction=True` or `TransactionTestCase` test restores the snapshot in place of a
  flush. So do a `flush` a test calls and a reused database at session start. Never reseed by hand.
- A test that needs a table without its seed deletes it inside its own transaction (`setUpTestData` or the test
  body), never in a session fixture.
- `available_apps`, `serialized_rollback` and `reset_sequences` skip the restore and are refused at collection.
- Use `transaction=True` only when real commits are the point (other connections, `select_for_update`
  contention, `database_sync_to_async`). It costs more than a rolled-back test.

## Network access

`addopts` runs pytest-socket: `connect()` works only to `127.0.0.1`, `localhost`, `::1`, `db`, `redis`,
`rabbitmq` and `meilisearch`. Anything else raises `SocketConnectBlockedError`, a `RuntimeError`, so no
`except OSError` swallows it.

- That error means the code called a real third party (payment provider, carrier, Resend, Cloudflare, Meta).
  Mock the client at its boundary, as neighbouring tests do.
- **Never add a third-party host to `--allow-hosts`**, and never use `enable_socket` or `socket_enabled`: they
  remove all blocking for the test.
- An `except Exception` or `except RuntimeError` around a call also hides the block
  (`src/order/webhooks/viva/` has some). So a failure-path test asserts that the mocked client was called.

## Patching

Patch a name where it is **looked up**, the module that uses it: `mock.patch("contact.tasks.send_email")`, not
`mock.patch("emails.send.send_email")`.

- `from emails.send import send_email` copies the name into the consumer at import, so a patch of the source
  changes nothing there.
- A `lazy from` import first used inside a patch of the source keeps the mock after the patch ends. That
  affects later tests in the worker, and depends on which tests ran before.
- For a seam many tests patch (`send_email`, `get_payment_provider`, carrier clients, the Meilisearch client,
  tenant credentials), the consumer imports the module and calls through it: `from emails import send`, then
  `send.send_email(...)`. A patch of the source then reaches every consumer.
- `patch.object(module, "name")` follows the same rules.

Three guards hold this. Only the second has a baseline, and it only shrinks.

| Guard | It fails when | Fix |
|---|---|---|
| Mock leaks (`tests/utils/mock_leaks.py`) | A first-party module still holds a mock after the test (an `ERROR at teardown` of that test) | Use `mock.patch` as a context manager or decorator, or `monkeypatch.setattr`. A `patcher.start()` needs `addfinalizer` |
| Defeated patches (`tests/unit/core/test_patch_targets_reach_their_consumers.py`) | A patch target `<module>.<Name>` is imported at the top of a module of `src/` (`lazy` included) | Patch the consumer, or use the module import above. Never add to `_BASELINE`; delete an entry you fixed |
| Lazy imports (`tests/unit/core/test_lazy_imports_resolve.py`) | A `lazy` import does not resolve, or two modules read each other's lazy names at import | Fix the name, or import one side eagerly where the dependency points the right way |

- The mock-leak guard reads the packages of `[tool.importlinter] root_packages`. A mock held by a module- or
  session-scoped fixture is reported only if it is still there after that fixture ends. The guard does not see a
  function from `create_autospec`.
- A dotted `lazy import a.b` without `as` resolves only `a`, and a second test requires the aliased form.

## Other guards over the source

- `tests/unit/core/test_discovery_is_complete.py`: start-up discovery imports `<app>.admin`, `<app>.tasks` and
  `<app>.emails`, never their submodules. A submodule a package's `__init__` forgot passes every other test,
  so this one fails on anything registered only once every module is imported. Add the import to `__init__`.
- `tests/unit/test_module_size.py`: no module of `src/`, `tests/` or `tests_mt/` is over 1,000 lines, migrations
  aside. Split it by responsibility (a test module follows its module), or open a docstring paragraph with
  `One unit:` and why.

## Every response is judged against the schema

`tests/response_contract.py` checks each response made through the test client (`APIClient` included) against
the schema of the URL conf that served it: the store's `schema.yml`, or the platform host's own.

- A JSON body of a documented status must satisfy the schema, `format` included (`uuid`, `date`, `date-time`,
  `email`, `uri`), at least as strictly as the storefront's parsers.
- A status with no JSON body is judged for its media type, or for an empty body.
- An undeclared error status (400 and up) is judged against `ApiError` or `ApiValidationError`, since any view
  can raise one. Under `/api/v1/builder/` only 401 and 403 may be undeclared.
- An undeclared 2xx or 3xx fails. Declare it.
- Only `OPTIONS` and `HEAD`, an unrouted path and the routes in `OUTSIDE_THE_SCHEMA` go unjudged. The terminal
  summary counts them.
- **Fix a failure in the serializer or its schema annotation, never by loosening the schema.** Loosening a
  response field is a two-release change, storefront first.
- `RequestFactory` tests call the view without the client and are not judged.

A drift that waits on a contract decision is marked on the test that meets it:

```python
@pytest.mark.known_schema_drift("GET", "/api/v1/...", 200, at="$.results[*].field", issue=N)
```

The body may fail only at the paths in `at` (a missing property by its own path), and the test fails once
nothing breaks the schema, so the markers only shrink.

## Helpers and limits

- `bind_tenant` sets `connection.tenant`. `bind_tenant_and_schema` also sets `schema_name`. Do not copy them.
- `openapi_schema` is the session fixture with the `spectacular` document (`tests.utils.openapi`).
- Count queries with `CaptureQueriesContext` or `django_assert_num_queries`.
- Drive WebSockets with `asgiref.testing.ApplicationCommunicator`
  (`tests/unit/asgi/test_websocket_stack.py`). Never import `channels.testing`: it imports daphne, which is not a
  dependency.
- Coverage must be at least 70% on the combined CI shards. A test body times out after 600 s. Fixture setup is
  excluded, so a hung fixture ends only with the CI job.

## Slow tests

A slow test usually repeats work its neighbours share. Find the cost with `--durations=25` and a profile,
then do it once and roll each test back:

- A migration test reverses history once per class (`migrate_to` in `setUpTestData`).
- Tests that only read a seeded store take the class-scoped `seeded_demo_store`
  (`tests/unit/devtools/conftest.py`).
- A module that needs an old shape holds it in a module-scoped transaction. That transaction does not survive a
  `TestCase` class, whose teardown closes the connections.

## Pages of the admin in a browser

`tests/integration/admin/test_both_themes.py` reads one page of each kind of the store's and the platform's admin
in Chrome, light and dark, at rest and with the pointer on everything. It fails with one line for each text or
icon with too little contrast (WCAG 2.2, 1.4.3 and 1.4.11).

- **It needs** `npm ci` and Chrome (`uv run playwright install chrome` if missing). Without them it fails; it
  never skips.
- **There is no server.** The test client renders the pages, and `tests/utils/contrast.py` answers Chrome with
  that HTML and Django's static files. The stylesheet is built for the run with the image's command
  (`built_stylesheet`, `tests/utils/stylesheet.py`).
- Two readers: axe's `color-contrast` rule, and `tests/utils/contrast.js` for what axe leaves undecided (covered
  or one-letter text, closed menus, field hints, icons, chart axes).
- Add a new kind of page, or a new shared part, to the list of pages. Another list or form of a kind it has
  is not needed.
- Fix a fault at its cause. A wrong palette step in one theme is corrected once, at the token in
  `src/static/css/admin.css`.

## The multi-tenant lane

`tests/conftest.py` removes multi-tenancy (`DATABASE_ROUTERS = []`, no `TenantMainMiddleware`), so it cannot see
schema-binding bugs: cross-schema foreign keys, cache-key leaks, seed migrations that miss new stores.
`tests_mt/` keeps the real `TenantSyncRouter` and `TenantMainMiddleware` and provisions two stores, `mt_smoke` and `mt_smoke_b`
(fixtures `mt_tenant`, `mt_tenant_b`).

- Run it from the repository root, serially: `uv run pytest tests_mt -n 0`. A bare `uv run pytest` does not
  collect it, and each xdist worker would build every schema again.
- `mt_store_schemas` migrates the two stores and `webside` at the same time, one `migrate_schemas --schema`
  process per store. Those processes do not see what the conftest assigns to `settings`. A migration that
  needs such a setting reads it from the environment, as with `MEILI_OFFLINE`.

## Source

| File | What it does |
|---|---|
| `pyproject.toml` | `[tool.pytest.ini_options]`, `[tool.coverage]` |
| `tests/settings.py`, `tests/conftest.py` | Settings and fixtures of `tests/` |
| `tests/migration_seed.py` | The seeded-row snapshot |
| `tests/db_server.py`, `tests/db_lifecycle.py`, `tests/db_options.py` | The test server, database cleanup, session options |
| `tests_mt/conftest.py` | The multi-tenant lane |

The code wins over this page.
