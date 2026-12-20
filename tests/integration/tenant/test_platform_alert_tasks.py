from unittest.mock import Mock, mock_open, patch

import pytest
from django.core import mail
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import override_settings

from core.exceptions import HealthCheckFailed
from core.tasks import backup_database_task
from tenant.tasks import (
    alert_failed_database_backup,
    monitor_system_health,
    scheduled_database_backup,
)

_DUMP_KWARGS = {
    "output_dir": "backups/scheduled",
    "filename": "scheduled_backup_20261220_030000",
    "compress": True,
    "format_type": "custom",
}


@pytest.mark.django_db
class TestMonitorSystemHealthTask:
    @patch("tenant.tasks.connections")
    @patch("tenant.tasks.cache")
    @patch("tenant.tasks.open", new_callable=mock_open)
    @patch("os.remove")
    @patch("tenant.tasks.logger")
    @override_settings(MEDIA_ROOT="/tmp/media")
    def test_monitor_system_health_all_passed(
        self, mock_logger, mock_remove, mock_file, mock_cache, mock_connections
    ):
        mock_cursor = Mock()
        mock_connections.__getitem__.return_value.cursor.return_value.__enter__.return_value = mock_cursor

        mock_cache.set.return_value = None
        mock_cache.get.return_value = "ok"
        mock_cache.failing_persistence_statuses.return_value = {}

        result = monitor_system_health()

        assert result["status"] == "healthy"
        assert result["checks"]["database"] is True
        assert result["checks"]["cache"] is True
        assert result["checks"]["storage"] is True
        assert len(result["errors"]) == 0

    @patch("tenant.tasks.connections")
    @patch("tenant.tasks.cache")
    @patch("tenant.tasks.open")
    @patch("tenant.tasks.logger")
    @override_settings(
        MEDIA_ROOT="/tmp/media",
        DEFAULT_FROM_EMAIL="admin@example.com",
        ADMINS=["admin@example.com"],
        LANGUAGE_CODE="en",
    )
    def test_monitor_system_health_database_failure(
        self,
        mock_logger,
        mock_file,
        mock_cache,
        mock_connections,
    ):
        mock_connections.__getitem__.return_value.cursor.side_effect = (
            Exception("DB error")
        )

        mock_cache.set.return_value = None
        mock_cache.get.return_value = "ok"
        mock_cache.failing_persistence_statuses.return_value = {}

        # Assert the TYPE, not a message substring: the point is that a
        # failed dependency is distinguishable from a bug in the task,
        # which `autoretry_for=(Exception,)` could not tell apart before.
        with pytest.raises(HealthCheckFailed, match="database"):
            monitor_system_health()

        [message] = mail.outbox
        assert message.to == ["admin@example.com"]
        assert "CRITICAL: System Health Check Failed" in message.subject
        # The subject names what broke. "System Health Check Failed"
        # alone makes every alert look identical in an inbox, which is
        # how the ACS ones ended up filtered away unread.
        assert "database" in message.subject

    @patch("tenant.tasks.connections")
    @patch("tenant.tasks.cache")
    @patch("tenant.tasks.open", new_callable=mock_open)
    @patch("os.remove")
    @patch("tenant.tasks.logger")
    @override_settings(MEDIA_ROOT="/tmp/media", ADMINS=["admin@example.com"])
    def test_monitor_system_health_cache_failure(
        self,
        mock_logger,
        mock_remove,
        mock_file,
        mock_cache,
        mock_connections,
    ):
        """A cache failure alerts and fails the run.

        It used to return "degraded" quietly: ``critical_passed`` read
        only the database, so nothing was mailed and nothing raised.
        Redis is the cache, the Channels layer and the SSR store at
        once — there is no version of it being down that a human
        should not hear about.
        """
        mock_cursor = Mock()
        mock_connections.__getitem__.return_value.cursor.return_value.__enter__.return_value = mock_cursor

        mock_cache.set.side_effect = Exception("Cache error")

        with pytest.raises(HealthCheckFailed, match="cache"):
            monitor_system_health()

        [message] = mail.outbox
        assert "cache" in message.subject

    @patch("tenant.tasks.connections")
    @patch("tenant.tasks.cache")
    @patch("tenant.tasks.logger")
    @override_settings(MEDIA_ROOT="/tmp/media", ADMINS=["admin@example.com"])
    def test_monitor_system_health_storage_failure(
        self, mock_logger, mock_cache, mock_connections
    ):
        mock_cursor = Mock()
        mock_connections.__getitem__.return_value.cursor.return_value.__enter__.return_value = mock_cursor

        mock_cache.set.return_value = None
        mock_cache.get.return_value = "ok"
        mock_cache.failing_persistence_statuses.return_value = {}

        # The storage probe uses ``default_storage`` (django.core.files.storage)
        # rather than raw ``open(MEDIA_ROOT/...)`` so it exercises the same
        # backend the app writes to (the shared media PVC in prod).  Patch
        # ``save`` to surface an OSError matching the ``except Exception``
        # branch in the task.
        with (
            patch(
                "django.core.files.storage.default_storage.save",
                side_effect=OSError("Storage error"),
            ),
            pytest.raises(HealthCheckFailed, match="storage"),
        ):
            monitor_system_health()

        [message] = mail.outbox
        assert "storage" in message.subject

    @patch("tenant.tasks.connections")
    @patch("tenant.tasks.cache")
    @patch("tenant.tasks.open", new_callable=mock_open)
    @patch("os.remove")
    @patch("tenant.tasks.logger")
    @override_settings(
        MEDIA_ROOT="/tmp/media",
        ADMINS=["admin@example.com"],
        LANGUAGE_CODE="en",
    )
    def test_a_redis_that_answers_but_cannot_persist_is_unhealthy(
        self,
        mock_logger,
        mock_remove,
        mock_file,
        mock_cache,
        mock_connections,
    ):
        """The 2026-09-09 outage, as a regression test.

        Redis kept serving reads and writes from memory the whole time
        its volume was full, so the set/get round-trip below passes —
        exactly as it did in production while every AOF rewrite failed
        with "No space left on device" and the pod was killed 42 times.
        The only thing that knew was Redis itself.

        The alert has to name the failing field, because "cache is
        down" sends someone to look at the wrong thing.
        """
        mock_cursor = Mock()
        mock_connections.__getitem__.return_value.cursor.return_value.__enter__.return_value = mock_cursor

        mock_cache.set.return_value = None
        mock_cache.get.return_value = "ok"
        mock_cache.failing_persistence_statuses.return_value = {
            "aof_last_bgrewrite_status": "err",
            "aof_last_write_status": "err",
        }

        with pytest.raises(HealthCheckFailed, match="cache"):
            monitor_system_health()

        [message] = mail.outbox
        body = message.body
        assert "aof_last_write_status=err" in body
        assert "aof_last_bgrewrite_status=err" in body
        assert "free space" in body

    @patch("tenant.tasks.connections")
    @patch("tenant.tasks.cache")
    @patch("tenant.tasks.logger")
    @override_settings(MEDIA_ROOT="/tmp/media", ADMINS=["admin@example.com"])
    def test_a_failed_alert_is_logged_and_does_not_mask_the_failure(
        self, mock_logger, mock_cache, mock_connections
    ):
        mock_connections.__getitem__.return_value.cursor.side_effect = (
            Exception("DB error")
        )
        mock_cache.get.return_value = "ok"
        mock_cache.failing_persistence_statuses.return_value = {}

        with (
            patch("tenant.tasks.send_email", side_effect=OSError("smtp down")),
            pytest.raises(HealthCheckFailed, match="database"),
        ):
            monitor_system_health()

        assert any(
            "Failed to send health check alert email" in str(call)
            for call in mock_logger.error.call_args_list
        )

    def test_the_monitor_never_retries(self):
        """Retrying a probe only re-asks the same question.

        It used to carry ``autoretry_for=(Exception,), max_retries=5``,
        and since the task emails from inside its own body, one outage
        became six identical alerts. An alert nobody can stand to read
        is the same as no alert — which is how we got here.
        """
        assert not getattr(monitor_system_health, "autoretry_for", ())


@pytest.mark.django_db
class TestScheduledDatabaseBackupTask:
    @patch("tenant.tasks.backup_database_task")
    @patch("tenant.tasks.logger")
    @override_settings(DATABASE_DUMP_DIR="dumps")
    def test_scheduled_backup_success(self, mock_logger, mock_backup):
        """The dump is queued alone, into the dump folder's ``scheduled``
        folder, with the errback that alerts if it fails for good: pruning
        is ``cleanup-old-backups``' own daily job."""
        result = scheduled_database_backup()

        assert result["status"] == "dispatched"
        mock_backup.apply_async.assert_called_once_with(
            kwargs={
                "output_dir": "dumps/scheduled",
                "filename": result["filename"],
                "compress": True,
                "format_type": "custom",
            },
            link_error=alert_failed_database_backup.s(),
        )

    @patch("tenant.tasks.backup_database_task")
    @patch("tenant.tasks.logger")
    @override_settings(
        DEFAULT_FROM_EMAIL="admin@example.com",
        ADMINS=["admin@example.com"],
        LANGUAGE_CODE="en",
    )
    def test_scheduled_backup_dispatch_failure(self, mock_logger, mock_backup):
        mock_backup.apply_async.side_effect = Exception("Broker unreachable")

        with pytest.raises(Exception, match="Broker unreachable"):
            scheduled_database_backup()

        [message] = mail.outbox
        assert message.to == ["admin@example.com"]
        assert "Scheduled Database Backup Failed" in message.subject
        assert "Broker unreachable" in message.body

    @patch("tenant.tasks.backup_database_task")
    @patch("tenant.tasks.logger")
    @override_settings(ADMINS=["admin@example.com"])
    def test_a_failed_alert_does_not_mask_the_backup_failure(
        self, mock_logger, mock_backup
    ):
        mock_backup.apply_async.side_effect = Exception("Broker unreachable")

        with (
            patch("tenant.tasks.send_email", side_effect=OSError("smtp down")),
            pytest.raises(Exception, match="Broker unreachable"),
        ):
            scheduled_database_backup()

        assert any(
            "Failed to send backup failure alert email" in str(call)
            for call in mock_logger.error.call_args_list
        )


@pytest.mark.django_db
class TestFailedDumpAlert:
    """The dump the nightly task queues alerts once it fails for good.

    These run the real task through Celery's eager ``apply``, which stores
    the failure and calls the errbacks the way a worker does.
    """

    @pytest.fixture(autouse=True)
    def _like_a_worker(self, settings):
        """Eager ``apply`` that fails, retries and calls errbacks as a
        worker does. Propagating stops a failure before Celery stores it
        or calls its errbacks, and an eager retry does not inherit
        ``throw=False``; Celery reads a stored result back under eager
        mode only with ``task_store_eager_result``.

        Both go through Django's settings, which Celery reads on each
        access: a key written into ``celery_app.conf`` itself stays there
        after the test (undoing it writes the old value back into the same
        layer) and hides every later test's ``settings.CELERY_*``."""
        settings.DEFAULT_FROM_EMAIL = "admin@example.com"
        settings.ADMINS = ["admin@example.com"]
        settings.LANGUAGE_CODE = "en"
        settings.CELERY_TASK_EAGER_PROPAGATES = False
        settings.CELERY_TASK_STORE_EAGER_RESULT = True

    @patch("core.tasks.management.call_command")
    def test_a_failed_dump_sends_one_alert_with_its_error(
        self, mock_call_command
    ):
        mock_call_command.side_effect = CommandError(
            "pg_dump: error: aborting because of server version mismatch"
        )

        outcome = backup_database_task.apply(
            kwargs=_DUMP_KWARGS,
            link_error=alert_failed_database_backup.s(),
        )

        assert outcome.state == "FAILURE"

        [message] = mail.outbox
        assert message.to == ["admin@example.com"]
        assert "Scheduled Database Backup Failed" in message.subject
        assert (
            "CommandError: pg_dump: error: aborting because of server "
            "version mismatch"
        ) in message.body.splitlines()

    @patch("core.tasks.management.call_command")
    def test_a_dump_that_retries_alerts_once_after_its_last_attempt(
        self, mock_call_command
    ):
        mock_call_command.side_effect = OperationalError(
            "connection to server lost"
        )

        outcome = backup_database_task.apply(
            kwargs=_DUMP_KWARGS,
            link_error=alert_failed_database_backup.s(),
        )

        assert outcome.state == "FAILURE"

        assert (
            mock_call_command.call_count == backup_database_task.max_retries + 1
        )
        [message] = mail.outbox
        assert (
            "OperationalError: connection to server lost"
            in message.body.splitlines()
        )

    @patch("core.tasks.management.call_command")
    def test_a_dump_run_by_hand_alerts_no_one(self, mock_call_command):
        mock_call_command.side_effect = CommandError("pg_dump: error")

        outcome = backup_database_task.apply(kwargs=_DUMP_KWARGS)

        assert outcome.state == "FAILURE"

        assert mail.outbox == []

    def test_a_failure_with_no_stored_error_still_alerts(self):
        alert_failed_database_backup("never-stored")

        [message] = mail.outbox
        assert (
            "Task never-stored failed; the result backend holds no error "
            "for it (state PENDING)"
        ) in message.body.splitlines()
