import logging
import os
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict

from django import db as django_db
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.core import management
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone

from core import celery_app
from core.cache import edge as edge_cache
from core.cache import invalidation as cache_invalidation
from core.cache.edge import EdgePurgeError
from core.cache.models import CachePurgeLog
from core.cache.service import CacheService
from core.cache.surfaces import SITEMAP_SEO_SURFACE, STORE_PAGES_SURFACE
from core.cache_backend import REDIS_UNAVAILABLE
from core.exceptions import (
    PurgeNotQueued,
    StorePagesPurgeFailed,
    StorePagesPurgeRefused,
)
from core.monitored_task import MonitoredTask
from core.publication import release_due_publications
from core.retention import (
    delete_in_batches,
    purge_expired_auth_tokens,
    purge_orphaned_user_sessions,
)
from core.retry import (
    TRANSIENT_DB_ERRORS,
    TRANSIENT_ERRORS,
)
from core.store_settings import store_setting
from core.unreferenced_files import sweep

logger = logging.getLogger(__name__)

#: The folder mkfs makes at the root of an ext4 volume for fsck's
#: orphaned blocks (``cleanup_old_backups`` does not walk it).
FILESYSTEM_RECOVERY_FOLDER = "lost+found"


class _DeletedLogFile(TypedDict):
    """One pruned development log file, as reported in the task's `extra`."""

    filename: str
    size: int
    modified: str


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def clear_expired_sessions_task():
    try:
        logger.info("Starting expired sessions cleanup")

        with transaction.atomic():
            management.call_command("clearsessions", verbosity=0)
            # By state, after ``clearsessions`` made the session table the
            # truth: the rows allauth and knox would only clean when the
            # same user came back.
            orphaned_user_sessions = purge_orphaned_user_sessions()
        # Once the sessions are gone for good: a session ended meanwhile takes
        # its token before its row, and two orders would wait for each other.
        expired_tokens = purge_expired_auth_tokens()

        return {
            "status": "success",
            "message": "All expired sessions deleted",
            "orphaned_user_sessions": orphaned_user_sessions,
            "expired_tokens": expired_tokens,
        }
    except Exception:
        logger.exception("Unexpected error in clear_expired_sessions")
        raise


@celery_app.task(base=MonitoredTask)
def invalidate_cache_surfaces_task():
    """Purge the cache surfaces the current schema's recent commits made stale.

    Queued by ``core.cache.invalidation`` after a write to a model a surface
    declares in ``invalidated_by``; runs in that schema (``TenantTask``).
    No retry: what a purge leaves undone, and what a task that failed or died
    had claimed, stays in the set for ``fanout_queue_owed_cache_purges``.
    """
    surfaces = cache_invalidation.run_queued_purge()
    return {"status": "success", "surfaces": surfaces}


@celery_app.task(
    base=MonitoredTask,
    autoretry_for=(PurgeNotQueued,),
    # 5, 10, 20 and 40 s, then a minute apart: a little over ten minutes.
    max_retries=13,
    retry_backoff=5,
    retry_backoff_max=60,
    retry_jitter=False,
    # ``MonitoredTask.on_failure`` logs the ERROR.
    throws=(PurgeNotQueued,),
)
def add_purge_names_task(names: dict[str, list[str]]):
    """Queue the purge of an edit made while Redis was away: ``names`` holds
    what goes into each set (``core.cache.invalidation.add_names_later``)."""
    try:
        cache_invalidation.add_names(names)
    except REDIS_UNAVAILABLE as exc:
        surfaces = [name for members in names.values() for name in members]
        raise PurgeNotQueued(
            f"Cache auto-invalidation could not be queued for "
            f"surfaces={surfaces} schema={django_db.connection.schema_name}; the write "
            "succeeded and these surfaces stay stale until their TTL expires "
            "or an operator purges them"
        ) from exc


@celery_app.task(
    base=MonitoredTask, name="tenant.tasks.fanout_queue_owed_cache_purges"
)
def fanout_queue_owed_cache_purges():
    """Queue the cache purge of each store that has something left to purge
    and no task waiting (``core.cache.invalidation.queue_owed_purges``).

    One task that asks Redis one question for each schema, the public one
    included, where ``run_for_all_tenants`` would queue a task for each. With
    Redis away there is nobody to ask, and the next minute's asks again.
    """
    try:
        return {"queued": cache_invalidation.queue_owed_purges()}
    except REDIS_UNAVAILABLE as exc:
        logger.warning("The sweep of owed cache purges was skipped: %s", exc)
        return {"queued": 0}


@celery_app.task(base=MonitoredTask)
def release_due_publications_task():
    """Act on the current store's rows whose publish date just passed.

    Nothing is saved when ``published_at`` passes, so no signal fires;
    this beat task is what notices (``core.publication``). No retry: the
    cursor moves only after a run succeeds, so the next minute's run
    repeats the window.
    """
    return {"released": release_due_publications()}


def _purge_store_surfaces(codes: list[str]) -> dict[str, str | int]:
    """Purge ``codes`` for the current store; raise for what stayed stale.

    ``StorePagesPurgeFailed``, which the tasks retry, when some failure
    may pass (no answer, a 408, 429 or 5xx, a lost database).
    ``StorePagesPurgeRefused``, which fails the task at once, when none
    can: a wrong token answers 401 again, and a store with no primary
    domain still has none. A backend this deployment does not configure
    is no failure (``CacheService`` reports it).
    """
    report = CacheService.purge(codes, include_related=False)
    failed = report.failed_surfaces
    if owed := sorted(name for s in failed for name in s.owed):
        raise StorePagesPurgeFailed(owed)
    if refused := sorted(name for s in failed for name in s.refused):
        raise StorePagesPurgeRefused(refused)
    return {"status": "success", "nuxt": report.nuxt_headline}


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=(StorePagesPurgeFailed,),
    retry_backoff=True,
    retry_jitter=True,
    # ``MonitoredTask.on_failure`` logs the ERROR; this keeps Celery's
    # own second one at INFO.
    throws=(StorePagesPurgeRefused,),
)
def purge_store_pages_task():
    """Purge every page the storefront has cached for the current store.

    Queued by ``tenant.signals`` when one of the store's feature switches
    really changes; runs in that store's schema (``TenantTask``).

    Retried while the purge can still succeed (``_purge_store_surfaces``):
    one switch queues one purge, so nothing later would make up for it,
    and the store would keep showing the feature until each page's copy
    expired. A purge is idempotent, so a retry is safe.
    """
    return _purge_store_surfaces([STORE_PAGES_SURFACE])


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=(StorePagesPurgeFailed,),
    retry_backoff=True,
    retry_jitter=True,
    throws=(StorePagesPurgeRefused,),
)
def purge_store_locales_task():
    """Purge what the storefront cached for the current store's languages.

    Queued by ``tenant.signals`` when ``Tenant.available_locales`` really
    changes; runs in that store's schema (``TenantTask``). Every page
    shows the language switcher and its hreflang set, and the sitemap
    lists each language's URLs, so both surfaces go. Retried like
    ``purge_store_pages_task``: one change queues one purge.
    """
    return _purge_store_surfaces([STORE_PAGES_SURFACE, SITEMAP_SEO_SURFACE])


@celery_app.task(
    base=MonitoredTask,
    max_retries=5,
    autoretry_for=(EdgePurgeError,),
    # Cloudflare's Free plan refills five purges a minute; back off past it.
    retry_backoff=15,
    retry_jitter=True,
)
def purge_edge_cache_task():
    """Purge storefront pages from Cloudflare after Nitro's were purged.

    Queued by ``core.cache.edge.schedule_purge``; runs in the schema that
    queued it (``TenantTask``): one store's pages, or every store's.
    """
    zones = edge_cache.run_scheduled_purge()
    return {"status": "success", "zones": zones}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def clear_all_cache_task():
    try:
        logger.info("Starting cache cleanup")
        # ``--all`` is REQUIRED: with no surfaces and no --all the command
        # falls through to its "list available surfaces" branch and purges
        # nothing, while this task still reported success.
        #
        # SCOPE: this clears the PUBLIC schema only. Beat fires in public
        # and surface patterns are built through ``make_key``, so
        # ``CustomCache._make_pattern`` embeds the ACTIVE schema and the
        # SCAN never leaves it (measured: from ``demo``,
        # ``cache.keys("*ViewSet_*")`` returns only ``demo:`` keys). A
        # comment here used to claim the opposite — that the wildcards
        # bypass the schema prefix and so already span every tenant — and
        # it was wrong in the direction that matters.
        #
        # Tenant caches are therefore NOT cleared by this job; they expire
        # on DEFAULT_CACHE_TTL, and targeted invalidation goes through
        # CacheService from the admin. Making this a fanout would start
        # wiping every store's cache on a schedule, which is a behaviour
        # change to decide deliberately rather than infer from the name.
        management.call_command("clear_cache", "--all", verbosity=0)

        return {"status": "success", "message": "Cache surfaces purged"}
    except Exception:
        logger.exception("Unexpected error in clear_cache")
        raise


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def clear_duplicate_history_task(excluded_fields=None, minutes=None):
    # Use cache-based lock to prevent concurrent execution
    lock_id = "clear_duplicate_history_lock"
    lock_timeout = 300  # 5 minutes

    # Try to acquire lock
    lock_acquired = cache.add(lock_id, "locked", lock_timeout)

    if not lock_acquired:
        logger.warning(
            "Another instance of clear_duplicate_history is already running, skipping"
        )
        return {
            "status": "skipped",
            "message": "Another instance is already running",
        }

    try:
        logger.info(
            "Starting duplicate history cleanup",
            extra={"excluded_fields": excluded_fields, "minutes": minutes},
        )

        # ``--auto``, like the sibling ``clear_old_history_task``.
        # Without a model name or this flag, simple-history's command
        # falls through to printing "Please specify a model or use the
        # --auto option" and does nothing — measured: 0 queries against
        # 4 with the flag — while this task went on to log "Successfully
        # cleaned duplicate history entries" and return success. The
        # daily per-tenant beat job has therefore never removed a
        # duplicate historical row, in any tenant.
        command_args = ["clean_duplicate_history", "--auto"]

        if minutes is not None:
            command_args.extend(["-m", str(minutes)])
        if excluded_fields:
            command_args.extend(["--excluded_fields", *excluded_fields])

        with transaction.atomic():
            management.call_command(*command_args)

        logger.info("Successfully cleaned duplicate history entries")
        return {
            "status": "success",
            "message": "Duplicate history entries cleaned",
            "parameters": {
                "excluded_fields": excluded_fields,
                "minutes": minutes,
            },
        }

    except Exception:
        logger.exception("Unexpected error in clear_duplicate_history")
        raise
    finally:
        cache.delete(lock_id)


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def clear_old_history_task(days=365):
    try:
        logger.info(
            f"Starting old history cleanup for entries older than {days} days"
        )

        command_args = ["clean_old_history"]
        if days is not None:
            command_args.extend(["--days", str(days)])
        command_args.append("--auto")

        with transaction.atomic():
            management.call_command(*command_args)

        logger.info(
            f"Successfully cleaned history entries older than {days} days"
        )
        return {
            "status": "success",
            "message": f"Old history entries cleaned (older than {days} days)",
        }

    except Exception:
        logger.exception("Unexpected error in clear_old_history")
        raise


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_admin_log_entries() -> dict[str, int]:
    """Delete ``django_admin_log`` rows older than ``ADMIN_LOG_RETENTION_DAYS``.

    The staff audit trail of the ACTIVE schema: a store's through
    ``tenant.tasks.fanout_purge_expired_admin_log_entries`` with that
    store's setting, the platform's own in public with the setting
    stored there. ``0`` keeps every row.
    """
    days = int(store_setting("ADMIN_LOG_RETENTION_DAYS"))
    if days <= 0:
        return {"deleted": 0}
    cutoff = timezone.now() - timedelta(days=days)
    deleted = delete_in_batches(LogEntry.objects.filter(action_time__lt=cutoff))
    if deleted:
        logger.info(
            "Purged %s admin log entries older than %s days", deleted, days
        )
    return {"deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_unreferenced_files() -> dict[str, int]:
    """Sweep the active store's uploads that no row names any more.

    Reports only, until the store's ``UNREFERENCED_FILES_DELETE_ENABLED`` is
    on (``core.unreferenced_files``).
    """
    return asdict(
        sweep(delete=store_setting("UNREFERENCED_FILES_DELETE_ENABLED"))
    )


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_DB_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def purge_expired_cache_purge_logs() -> dict[str, int]:
    """Delete ``CachePurgeLog`` rows older than the retention period.

    ``CACHE_PURGE_LOG_RETENTION_DAYS``. The table lives in the public
    schema only and holds every store's purges (tagged by
    ``schema_name``), so this runs once from beat, not per tenant.
    """
    cutoff = timezone.now() - timedelta(
        days=settings.CACHE_PURGE_LOG_RETENTION_DAYS
    )
    deleted = delete_in_batches(
        CachePurgeLog.objects.filter(created_at__lt=cutoff)
    )
    if deleted:
        logger.info("Purged %s cache purge log rows", deleted)
    return {"deleted": deleted}


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def clear_expired_notifications_task(days=365):
    try:
        logger.info("Starting expired notifications cleanup")

        command_args = ["expire_notifications"]

        if days is not None:
            command_args.extend(["--days", str(days)])

        with transaction.atomic():
            management.call_command(*command_args)

        return {"status": "success", "message": "Expired notifications deleted"}

    except Exception:
        logger.exception("Unexpected error in clear_expired_notifications")
        raise


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    soft_time_limit=300,
    time_limit=600,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def clear_development_log_files_task(days=7):
    """
    Clean up log files in development Docker environment only.
    This task only runs in Docker development, not in Kubernetes.
    """
    if os.getenv("KUBERNETES_SERVICE_HOST"):
        logger.info("Skipping log cleanup - running in Kubernetes")
        return {
            "status": "skipped",
            "reason": "kubernetes environment detected",
        }

    if not os.path.exists("/.dockerenv"):
        logger.info("Skipping log cleanup - not in Docker environment")
        return {"status": "skipped", "reason": "not in docker environment"}

    logs_path = os.path.join(settings.BASE_DIR, "logs")

    if not os.path.exists(logs_path):
        logger.warning(f"Logs directory does not exist: {logs_path}")
        return {
            "status": "skipped",
            "reason": "logs directory not found",
            "path": logs_path,
        }

    # Typed record, not a bare dict literal: `{"filename": str, "size":
    # int, ...}` infers a value type of `str | int`, so `sum(f["size"]
    # for f in deleted_files)` cannot be shown to be summing numbers.
    deleted_files: list[_DeletedLogFile] = []
    errors = []
    cutoff_date = timezone.now() - timedelta(days=days)

    try:
        for filename in os.listdir(logs_path):
            file_path = os.path.join(logs_path, filename)

            if not os.path.isfile(file_path):
                continue

            should_cleanup = (
                filename.endswith((".log", ".bak", ".old"))
                or ".log." in filename
                or "backup" in filename.lower()
            )

            if not should_cleanup:
                continue

            try:
                file_mtime = os.path.getmtime(file_path)
                file_date = datetime.fromtimestamp(
                    file_mtime, tz=timezone.get_current_timezone()
                )

                if file_date < cutoff_date:
                    file_size = os.path.getsize(file_path)
                    os.remove(file_path)
                    deleted_files.append(
                        _DeletedLogFile(
                            filename=filename,
                            size=file_size,
                            modified=file_date.isoformat(),
                        )
                    )

            except OSError as e:
                logger.error(f"Error processing file {filename}: {e}")
                errors.append({"file": filename, "error": str(e)})

    except OSError:
        logger.exception("Error accessing logs directory")
        raise

    message = f"Deleted {len(deleted_files)} development log files older than {days} days"
    logger.info(
        message,
        extra={
            "deleted_count": len(deleted_files),
            "total_size": sum(f["size"] for f in deleted_files),
            "environment": "docker_development",
        },
    )

    return {
        "status": "success",
        "message": message,
        "deleted_count": len(deleted_files),
        "deleted_files": deleted_files[:20],
        "errors": errors,
    }


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    soft_time_limit=1800,
    time_limit=2400,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
)
def backup_database_task(
    output_dir=settings.DATABASE_DUMP_DIR,
    filename=None,
    compress=False,
    format_type="custom",
):
    try:
        logger.info(
            "Starting database backup",
            extra={
                "output_dir": output_dir,
                "backup_filename": filename,
                "compress": compress,
                "backup_format": format_type,
            },
        )

        command_args = ["backup_database"]

        if output_dir:
            command_args.extend(["--output-dir", output_dir])

        if filename:
            command_args.extend(["--filename", filename])

        if compress:
            command_args.append("--compress")

        if format_type and format_type in ["custom", "plain", "tar"]:
            command_args.extend(["--format", format_type])

        start_time = timezone.now()

        management.call_command(*command_args)

        duration = (timezone.now() - start_time).total_seconds()

        backup_dir = Path(settings.BASE_DIR) / output_dir

        backup_file = None
        file_size = 0

        if backup_dir.exists():
            backup_files = [
                f
                for f in backup_dir.iterdir()
                if f.is_file()
                and (
                    f.name.startswith("backup_")
                    or (filename and f.name.startswith(filename))
                )
            ]

            if backup_files:
                backup_file = max(backup_files, key=lambda f: f.stat().st_mtime)
                file_size = backup_file.stat().st_size

        success_message = (
            f"Database backup completed successfully in {duration:.2f} seconds"
        )

        if backup_file:
            success_message += (
                f". File: {backup_file.name}, Size: {file_size:,} bytes"
            )

        logger.info(
            success_message,
            extra={
                "duration": duration,
                "file_size": file_size,
                "backup_file_path": str(backup_file) if backup_file else None,
            },
        )

        return {
            "status": "success",
            "result_message": success_message,
            "duration": duration,
            "file_size": file_size,
            "backup_file": str(backup_file) if backup_file else None,
            "timestamp": start_time.isoformat(),
            "parameters": {
                "output_dir": output_dir,
                "backup_filename": filename,
                "compress": compress,
                "backup_format": format_type,
            },
        }

    except Exception:
        # A failed dump has to surface as a FAILED task. Catching
        # CommandError here and returning ``{"status": "error"}`` made
        # Celery record SUCCESS, MonitoredTask.on_success log "completed
        # successfully", the autoretry never fire, and the cleanup then
        # chained to it keep pruning the retention window — so a
        # pg_dump/server major mismatch went unnoticed for a week while
        # the backup PVC drained to zero (2026-09-02).
        logger.exception("Database backup failed")
        raise


@celery_app.task(
    base=MonitoredTask,
    max_retries=3,
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,
)
def cleanup_old_backups():
    """Delete every file under ``DATABASE_DUMP_DIR``, in any folder, older
    than ``DATABASE_DUMP_RETENTION_DAYS``.

    One rule for the whole volume, so the retention the privacy policy
    states holds for every dump: the nightly ones, a hand-run
    ``backup_database`` in the root or in a folder of its own. It used to
    prune the nightly folder after each dump and the root's own files
    weekly at 30 days, which left a dump in any other folder for good.

    A folder it cannot list fails the run once every readable folder is
    pruned: its dumps may be past the retention, so it never reports success.
    """
    backup_path = Path(settings.BASE_DIR) / settings.DATABASE_DUMP_DIR
    days = settings.DATABASE_DUMP_RETENTION_DAYS
    try:
        if not backup_path.exists():
            logger.warning(f"Backup directory does not exist: {backup_path}")
            return {
                "status": "skipped",
                "reason": "backup directory not found",
                "path": str(backup_path),
            }

        cutoff_date = timezone.now() - timedelta(days=days)
        deleted_files = []
        total_size_freed = 0

        logger.info(
            f"Cleaning up backup files older than {days} days in {backup_path}"
        )

        # ``rglob`` swallows a folder it cannot list and yields nothing for
        # it, so the run would report success with that folder's expired
        # dumps still on the volume. ``walk`` hands each such error to
        # ``on_error`` instead.
        unreadable: list[OSError] = []
        on_own_volume = backup_path.is_mount()
        for folder, dirs, names in backup_path.walk(on_error=unreadable.append):
            if on_own_volume and folder == backup_path:
                # The filesystem's own recovery folder: mkfs makes it at
                # the root of a volume, owned by root and closed to this
                # process, and fsck files orphaned blocks there. No dump
                # is ever written to it, so it is not walked.
                with suppress(ValueError):
                    dirs.remove(FILESYSTEM_RECOVERY_FOLDER)
            for file_name in names:
                backup_file = folder / file_name
                if not backup_file.is_file():
                    continue
                name = str(backup_file.relative_to(backup_path))

                try:
                    file_mtime = backup_file.stat().st_mtime
                    file_date = datetime.fromtimestamp(
                        file_mtime, tz=timezone.get_current_timezone()
                    )

                    if file_date < cutoff_date:
                        file_size = backup_file.stat().st_size
                        backup_file.unlink()

                        deleted_files.append(
                            {
                                "filename": name,
                                "size": file_size,
                                "modified": file_date.isoformat(),
                            }
                        )
                        total_size_freed += file_size

                except OSError as e:
                    logger.error(f"Error processing backup file {name}: {e}")

        message = f"Cleaned up {len(deleted_files)} old backup files, freed {total_size_freed:,} bytes"

        if unreadable:
            # Every readable folder is pruned first, then the run FAILS:
            # a folder that cannot be listed may hold dumps past the
            # retention the privacy policy states, and a "success" would
            # hide that. No retry: a permission error is not transient.
            folders = ", ".join(sorted({str(e.filename) for e in unreadable}))
            raise OSError(
                f"{message}, but could not read {len(unreadable)} "
                f"folder(s), so their dumps were not checked: {folders}"
            )

        logger.info(
            message,
            extra={
                "deleted_count": len(deleted_files),
                "total_size_freed": total_size_freed,
                "backup_dir": str(backup_path),
            },
        )

        return {
            "status": "success",
            "message": message,
            "deleted_count": len(deleted_files),
            "total_size_freed": total_size_freed,
            "deleted_files": deleted_files[:10],
        }

    except Exception:
        logger.exception("Error during backup cleanup")
        raise


def validate_task_configuration():
    required_settings = [
        "DEFAULT_FROM_EMAIL",
        "ADMINS",
        "MEDIA_ROOT",
        "BASE_DIR",
    ]

    missing_settings = []
    for setting in required_settings:
        if not hasattr(settings, setting):
            missing_settings.append(setting)

    if missing_settings:
        raise ImproperlyConfigured(
            f"Missing required settings: {', '.join(missing_settings)}"
        )

    logger.info("Task configuration validated successfully")
