"""The pool watch's rule on its own, without a database
(``core.db.pool_watch``): a check is never run twice at once, a hand-out
while it runs keeps the worker, a worker is ended once, and gunicorn's own
config loader switches the watch on.

A connection here is a weak-referenceable object: the watch only counts how
long each one has been out of its pool.
"""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings as django_settings
from gunicorn.app.base import Application

from core.db import pool_watch

BOUND = 0.01
ENDS_WORKER = [mock.call(os.getpid(), signal.SIGTERM)]
POOL = object()
FULL = {"pool_max": 1, "pool_size": 1, "pool_available": 0}


@pytest.fixture(autouse=True)
def short_bound(settings):
    settings.DB_POOL_LEAK_SECONDS = BOUND


@pytest.fixture
def kill() -> Iterator[mock.MagicMock]:
    with mock.patch("os.kill") as kill:
        yield kill


def a_worker_with_a_leaked_connection() -> tuple[pool_watch.PoolWatch, object]:
    watch = pool_watch.PoolWatch()
    watch.end_worker_when_stuck()
    connection = mock.Mock()
    watch.handed_out(POOL, connection)
    time.sleep(BOUND * 2)
    return watch, connection


def test_a_hand_out_while_the_database_is_checked_keeps_the_worker(kill):
    watch, connection = a_worker_with_a_leaked_connection()

    def answers_while_the_connection_comes_back() -> bool:
        watch.given_back(POOL, connection)
        watch.handed_out(POOL, connection)
        return True

    watch.wait_ran_out(
        POOL, lambda: FULL, answers_while_the_connection_comes_back
    )

    assert kill.call_args_list == []


def test_a_wait_that_runs_out_during_a_check_starts_no_second_one(kill):
    watch, _ = a_worker_with_a_leaked_connection()
    checks = []

    def answers() -> bool:
        checks.append("check")
        if len(checks) == 1:
            # Another request's wait runs out while this check runs.
            watch.wait_ran_out(POOL, lambda: FULL, answers)
        return True

    watch.wait_ran_out(POOL, lambda: FULL, answers)

    assert (checks, kill.call_args_list) == (["check"], ENDS_WORKER)


def test_a_worker_is_ended_once(kill):
    watch, _ = a_worker_with_a_leaked_connection()
    checks = []

    def answers() -> bool:
        checks.append("check")
        return True

    for _ in range(3):
        watch.wait_ran_out(POOL, lambda: FULL, answers)

    assert (checks, kill.call_args_list) == (["check"], ENDS_WORKER)


def test_a_failed_log_still_signals_the_worker(kill):
    watch, _ = a_worker_with_a_leaked_connection()
    failure = RuntimeError("the log failed")
    with (
        mock.patch.object(pool_watch.logger, "error", side_effect=failure),
        pytest.raises(RuntimeError) as raised,
    ):
        watch.wait_ran_out(POOL, lambda: FULL, lambda: True)

    assert raised.value is failure
    assert kill.call_args_list == ENDS_WORKER


class ConfigOnly(Application):
    """Gunicorn's own loading of a config file, without a server."""

    def load_config(self):
        self.load_config_from_file(
            str(Path(django_settings.BASE_DIR) / "gunicorn.conf.py")
        )

    def load(self):
        raise AssertionError("no app is loaded here")


def test_gunicorn_switches_the_watch_on_in_each_worker(kill):
    watch = pool_watch.PoolWatch()
    connection = mock.Mock()
    with mock.patch.object(pool_watch, "watch", watch):
        ConfigOnly().cfg.post_worker_init(mock.Mock())
        watch.handed_out(POOL, connection)
        time.sleep(BOUND * 2)
        watch.wait_ran_out(POOL, lambda: FULL, lambda: True)

    assert kill.call_args_list == ENDS_WORKER
