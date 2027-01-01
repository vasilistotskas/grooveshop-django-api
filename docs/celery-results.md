# Celery task results

What the result backend stores, where, and what to ask it. Source:
`src/settings/celery.py` (the `CELERY_*` result settings), `src/core/result_backend.py`
(`TenantDatabaseBackend`), `src/admin/system.py` (`TaskResultAdmin`),
`tests/settings.py`. The code wins over this page.

**Only task FAILURES are stored.** `CELERY_TASK_IGNORE_RESULT` is on, so a
successful task writes nothing; `CELERY_TASK_STORE_ERRORS_EVEN_IF_IGNORED`
keeps failures and retries, which land in `django_celery_results` in the
**public schema only** (the app is in SHARED_APPS, deliberately not
TENANT_APPS) and are surfaced by the platform dashboard and its Task
Results page. The result backend is `core.result_backend.TenantDatabaseBackend`
(not an environment setting — Celery prefers a `CELERY_RESULT_BACKEND` env var
over the Django setting, so `tests/settings.py` pins it): it writes the
`_schema_name` header a task was published with into `TaskResult.meta`, so
every failure row says which store it ran for, hard time limits included. The
Task Results admin (`admin.system.TaskResultAdmin`, platform-only) shows a Store
column and a Store filter built on it. Consequences: adding a `chord()` or `group()` — which do
need results — means setting `ignore_result=False` on that task, not
flipping the global; and "did the nightly task run?" is answered by
`scheduler.PeriodicTask.last_run_at` or `MonitoredTask`'s log line, never by that
table. The reasoning is spelled out where the settings are defined.

**A `RETRY` row means a task retrying now.** A retry keeps the task id and
stores the row as `RETRY`; a final failure overwrites it as `FAILURE`. A
final success of an ignored result stores nothing, so
`TenantDatabaseBackend.mark_as_done` deletes the row of a task that succeeded
after a retry (`forget`). Without that, every task that recovered kept a
`RETRY` row for the 30 days of `CELERY_RESULT_EXPIRES`: 219 of 235 rows in
production in the 30 days to 2026-12-03. A task that keeps its result
(`ignore_result=False`) stores its success over the row instead.

**A retry can happen before the body runs.** `TenantTask` applies the task's
`autoretry_for` policy to transient database errors while opening the lock
session, taking the lock, reading the store or its archive and entering the
store or public schema. The retry keeps the original `_schema_name` and
shares the body's retry budget and backoff. Celery handles the body itself.
A task without `autoretry_for` that declares its `max_retries` (the order
emails, which retry by hand in their body; a newsletter sign-up) is tried again
that many times, `default_retry_delay` apart: its body has not run, so nothing
can happen twice. A task that declares neither (a sweep, a fan-out) fails, and
its schedule runs it again. So a task that somebody waits for and no schedule
repeats declares one of the two. A destroyed store is skipped with a warning.
