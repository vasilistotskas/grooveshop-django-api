import datetime
import os
from os import makedirs, path, remove
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase

from core import celery
from core.tasks import clear_development_log_files_task

_real_path_exists = os.path.exists


class CeleryConfigTestCase(TestCase):
    @patch("core.celery.GrooveShopCelery")
    def test_create_celery_app(self, mock_celery):
        mock_celery_instance = mock_celery.return_value

        app = celery.create_celery_app()

        self.assertTrue(mock_celery.called)
        mock_celery_instance.config_from_object.assert_called_once_with(
            "django.conf:settings", namespace="CELERY"
        )
        self.assertTrue(app.autodiscover_tasks.called)

    @patch("core.celery.GrooveShopCelery")
    def test_settings_are_the_only_config_source(self, mock_celery):
        """No ``conf.update()`` in ``create_celery_app``, ever.

        A key supplied by ``config_from_object`` is resolved from that
        source on every read, so a literal passed to a later
        ``conf.update()`` is shadowed rather than applied. This file used
        to assert the opposite ("config_from_object is called first, then
        conf.update overrides") and the block it was guarding shipped
        ``task_ignore_result=False``, ``task_soft_time_limit=300`` and
        ``task_time_limit=600`` — none of which were ever in effect.
        Adding one back is silently a no-op, so fail loudly instead.
        """
        celery.create_celery_app()

        mock_celery.return_value.conf.update.assert_not_called()

    def test_effective_config_comes_from_django_settings(self):
        """The values the workers actually run with.

        Asserted against ``settings`` rather than literals so the test
        cannot drift from the source of truth it is protecting.
        """
        conf = celery.celery_app.conf

        self.assertEqual(
            conf["task_soft_time_limit"], settings.CELERY_TASK_SOFT_TIME_LIMIT
        )
        self.assertEqual(
            conf["task_time_limit"], settings.CELERY_TASK_TIME_LIMIT
        )
        self.assertEqual(
            conf["task_ignore_result"], settings.CELERY_TASK_IGNORE_RESULT
        )
        self.assertEqual(
            conf["worker_pool_restarts"], settings.CELERY_WORKER_POOL_RESTARTS
        )
        # Celery's own default is 4.0s, which is not enough time for a
        # forked child to import this Django app inside a CPU-limited
        # container — production logged "Timed out waiting for UP
        # message" twice in six hours. Asserting the RESOLVED value
        # rather than the setting's existence is the point: a later
        # conf.update() in src/core/celery.py would be silently inert, which
        # is exactly how task_ignore_result once ended up not applying.
        self.assertEqual(
            conf["worker_proc_alive_timeout"],
            settings.CELERY_WORKER_PROC_ALIVE_TIMEOUT,
        )
        self.assertGreater(
            conf["worker_proc_alive_timeout"],
            4.0,
            "still at Celery's default — a slow fork will be killed "
            "rather than waited for",
        )

    def test_connection_loss_cancels_running_acks_late_tasks(self):
        conf = celery.celery_app.conf
        self.assertTrue(conf["task_acks_late"])
        self.assertIs(
            conf["worker_cancel_long_running_tasks_on_connection_loss"], True
        )

    def tearDown(self):
        celery.app = None
        celery.debug_task = None
        super().tearDown()


class CleanupLogFilesTaskTest(TestCase):
    days = 30

    def setUp(self):
        self.logs_path = path.join(settings.BASE_DIR, "logs")
        makedirs(self.logs_path, exist_ok=True)

        self.old_file = path.join(self.logs_path, "logs_01-01-2000.log.1")
        self.new_file = path.join(self.logs_path, "logs_01-01-3000.log")

        with open(self.old_file, "w") as f:
            f.write("Old file")

        with open(self.new_file, "w") as f:
            f.write("New file")

        old_time = (
            datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(days=31)
        ).timestamp()
        os.utime(self.old_file, (old_time, old_time))

    def tearDown(self):
        if path.exists(self.old_file):
            remove(self.old_file)
        if path.exists(self.new_file):
            remove(self.new_file)
        super().tearDown()

    @patch("core.tasks.os.getenv")
    @patch("core.tasks.os.path.exists")
    def test_cleanup_log_files_task(self, mock_exists, mock_getenv):
        mock_getenv.side_effect = lambda key, default=None: {
            "KUBERNETES_SERVICE_HOST": None,
        }.get(key, default)

        def mock_exists_side_effect(check_path):
            if check_path == "/.dockerenv":
                return True
            return _real_path_exists(check_path)

        mock_exists.side_effect = mock_exists_side_effect

        clear_development_log_files_task(self.days)

        self.assertFalse(path.exists(self.old_file))
        self.assertTrue(path.exists(self.new_file))

    @patch("core.tasks.os.getenv")
    @patch("core.tasks.os.path.exists")
    def test_does_not_remove_recent_logs(self, mock_exists, mock_getenv):
        mock_getenv.side_effect = lambda key, default=None: {
            "KUBERNETES_SERVICE_HOST": None,
        }.get(key, default)

        def mock_exists_side_effect(check_path):
            if check_path == "/.dockerenv":
                return True
            return _real_path_exists(check_path)

        mock_exists.side_effect = mock_exists_side_effect

        recent_file = path.join(self.logs_path, "logs_01-01-2021.log.1")
        with open(recent_file, "w") as f:
            f.write("Recent file")

        recent_time = (
            datetime.datetime.now(tz=datetime.UTC)
            - datetime.timedelta(days=self.days - 1)
        ).timestamp()
        os.utime(recent_file, (recent_time, recent_time))

        clear_development_log_files_task(self.days)

        self.assertTrue(path.exists(recent_file))

        if path.exists(recent_file):
            remove(recent_file)

    @patch("core.tasks.os.getenv")
    @patch("core.tasks.os.path.exists")
    def test_skips_in_kubernetes_environment(self, mock_exists, mock_getenv):
        mock_getenv.side_effect = lambda key, default=None: {
            "KUBERNETES_SERVICE_HOST": "10.0.0.1",
        }.get(key, default)

        result = clear_development_log_files_task(self.days)

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "kubernetes environment detected")

    @patch("core.tasks.os.getenv")
    @patch("core.tasks.os.path.exists")
    def test_skips_outside_docker_environment(self, mock_exists, mock_getenv):
        mock_getenv.side_effect = lambda key, default=None: {
            "KUBERNETES_SERVICE_HOST": None,
        }.get(key, default)

        def mock_exists_side_effect(path):
            if path == "/.dockerenv":
                return False
            return os.path.exists(path)

        mock_exists.side_effect = mock_exists_side_effect

        result = clear_development_log_files_task(self.days)

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "not in docker environment")
