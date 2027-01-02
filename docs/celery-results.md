# Celery task results

What the result backend stores, and where to look for "did it fail?" and "did it run?". Read it before you
add a `chord()` or `group()`, or read `django_celery_results`.

## What is stored

- **Only failures and retries.** `CELERY_TASK_IGNORE_RESULT` is on, so a successful task writes nothing
  unless it sets `ignore_result=False`.
  `CELERY_TASK_STORE_ERRORS_EVEN_IF_IGNORED` keeps the rest.
- **One table, in the `public` schema** (`django_celery_results` is in `SHARED_APPS` only). The platform
  dashboard and its Task Results page show it (`admin.system.TaskResultAdmin`).
- **Every row names its store.** The backend `core.result_backend.TenantDatabaseBackend` copies the
  `_schema_name` header of the message into `TaskResult.meta`, hard time limits included. Task Results
  has a Store column and filter.
- **A lost worker leaves no row.** The message is requeued, and its next run is stored or not.
- **Rows expire** after `CELERY_RESULT_EXPIRES` (30 days).

The backend is not an environment setting. Celery prefers a `CELERY_RESULT_BACKEND` environment variable
over the Django setting, so `tests/settings.py` sets that variable to the setting's value.

## Where to look

| Question | Answer |
|---|---|
| Did the task fail? | Task Results |
| Did a scheduled task run? | `scheduler.PeriodicTask.last_run_at`, or the success log line of `MonitoredTask` |
| Do I need the result (`chord()`, `group()`)? | Set `ignore_result=False` on that task. Do not change the global. |

## `RETRY` rows

A `RETRY` row means a task that is retrying now.

- A retry keeps the task id and stores the row as `RETRY`. A final failure overwrites it as `FAILURE`.
- A final success of an ignored result stores nothing, so `TenantDatabaseBackend.mark_as_done` deletes the
  row. A task with `ignore_result=False` stores its success over it instead.

## A database that is away when a task starts

`TenantTask` opens the store before the body runs: a database session for the store's lock, the lock and
the store's row. If the database is away then, nothing has run, so the task is published again.

| | |
|---|---|
| Which tasks | Those that declare `autoretry_for`, whatever errors it names, or their own `max_retries` |
| Which not | A sweep or fan-out that declares neither (its schedule runs it again), one with `max_retries=0`, and an error named in `dont_autoretry_for` |
| Waits | Up to `DB_OUTAGE_MAX_RETRIES` (10) tries: at most 30 s before the first, doubling to ten minutes (`src/core/retry.py`) |

- A new task that nothing runs again must declare one of the two, or a database outage loses it.
- These tries are counted in their own header, `STORE_ENTRY_TRIES`. The body starts with all of its
  retries, and a task that asks whether an earlier run left something behind is told no.
- A store destroyed meanwhile is skipped with a warning.
- While the database is away the `RETRY` row cannot be stored either, and Celery can log the task as
  failed although its next try is queued.

## Source

| File | What it does |
|---|---|
| `src/settings/celery.py` | The `CELERY_*` result settings, with their reasons |
| `src/core/result_backend.py` | The store tag and the `RETRY` cleanup |
| `src/tenant/celery.py` | `TenantTask`: the store entry and its retries |
| `src/admin/system.py` | `TaskResultAdmin` |
| `tests/settings.py` | The test backend |

The code wins over this page.
