"""What a batched purge could not do stays in its set, and a sweep repeats it.

The batched purge used to settle its whole claim and end as a success, so an
edit made while the storefront was restarting stayed invisible until the
cache's TTL ran out. The fakes stand where ``requests.post`` and the broker
do: the clients, ``CacheService``, the tasks and the Redis keys are real.
"""

from __future__ import annotations

import logging
import socket
from collections.abc import Generator
from contextlib import contextmanager
from itertools import repeat
from unittest import mock

import pytest
import requests
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import connection
from django.db.utils import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from urllib3.exceptions import MaxRetryError, NewConnectionError

from blog import page_purge
from core import tasks as core_tasks
from core.cache import edge, invalidation
from core.cache import gateway as gateway_client
from core.cache import nuxt as nuxt_client
from core.cache import service as cache_service
from core.cache.backends import PurgeFailure, request_failure
from core.cache.models import CachePurgeLog
from core.cache.registry import get_surface
from core.cache.service import CacheService

pytestmark = pytest.mark.django_db

STOREFRONT = "http://storefront.test"
GATEWAY = "http://gateway.test"
TASK = core_tasks.invalidate_cache_surfaces_task
SLOW = requests.ReadTimeout("read timed out")
REFUSED = requests.ConnectionError(
    MaxRetryError(
        mock.Mock(), "/purge", NewConnectionError(mock.Mock(), "refused")
    )
)


class Backends:
    """The storefront's and the gateway's purge endpoints. Storefront calls
    are recorded by the surface whose patterns they name, gateway calls as
    ``gateway``. Each answers 200 unless ``answers`` holds other statuses for
    it, or exceptions to raise."""

    CODES = (
        "categories",
        "loyalty",
        "page_config",
        "pay_way",
        "products",
        "redirects",
        "shipping",
    )

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answers = {}
        self.body = b'{"matched": 1, "deleted": 1, "removed": 1}'

    def post(self, url, *, json, headers, timeout):
        name = "gateway"
        if url.startswith(STOREFRONT):
            name = next(
                (
                    code
                    for code in self.CODES
                    if list(get_surface(code).nuxt_patterns) == json["patterns"]
                ),
                "other",
            )
        self.calls.append(name)
        answer = next(self.answers.get(name, repeat(200)), 200)
        if isinstance(answer, BaseException):
            raise answer
        response = requests.Response()
        response.status_code = answer
        response.url = url
        response._content = self.body
        return response

    def storefront_answers(self, answer: int | Exception) -> None:
        self.answers |= {code: repeat(answer) for code in self.CODES}

    def take(self) -> list[str]:
        calls, self.calls = self.calls, []
        return calls


class Worker:
    """The purge tasks that wait, run when a test says so."""

    def __init__(self) -> None:
        self.waiting = 0

    def publish(self, *args, countdown, **options) -> None:
        assert countdown == invalidation.PURGE_DELAY_SECONDS
        self.waiting += 1

    def run(self) -> None:
        assert self.waiting, "no task was queued"
        self.waiting -= 1
        result = TASK.apply()
        assert result.successful(), result.traceback

    def sweep(self) -> int:
        """The minute's sweep; how many purges it queued."""
        result = core_tasks.fanout_queue_owed_cache_purges.apply()
        assert result.successful(), result.traceback
        return result.result["queued"]

    def sweep_and_run(self) -> None:
        assert self.sweep() == 1
        self.run()


@pytest.fixture
def backends(settings):
    settings.NUXT_INTERNAL_BASE_URL = STOREFRONT
    settings.NUXT_CACHE_PURGE_TOKEN = "token"
    settings.AGENT_GATEWAY_INTERNAL_URL = GATEWAY
    settings.AGENT_GATEWAY_INTERNAL_SECRET = "secret"
    settings.DISABLE_CACHE = False
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    fake = Backends()
    with mock.patch("requests.post", fake.post):
        yield fake


@pytest.fixture
def worker():
    fake = Worker()
    with mock.patch.object(TASK, "apply_async", fake.publish):
        yield fake


@pytest.fixture
def clock():
    """What ``_report_outages`` reads the time from."""
    with mock.patch.object(invalidation, "time") as time:
        time.time.return_value = 1_000_000.0
        yield time.time


def _edit(*codes: str) -> None:
    for code in codes:
        invalidation.mark_surface_stale(code)


def _pending() -> set[str]:
    return set(cache.set_members(invalidation._PENDING_KEY))


def _flag_expires() -> None:
    """The minute the flag lives has passed."""
    cache.delete(invalidation._SCHEDULED_KEY)


def _errors(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def _refused(*names: str) -> str:
    return (
        f"Cache surfaces={list(names)} schema=public could not be purged and "
        "will not be tried again: another try gets the same answer. They "
        "stay stale until their TTL expires"
    )


def _outage(backend: str, seconds: int, *names: str) -> str:
    return (
        f"Cache surfaces={list(names)} schema=public are stale in the "
        f"{backend} cache, which could not be purged for {seconds} seconds; "
        "it is tried again every minute until it succeeds"
    )


@contextmanager
def _another_session_purges() -> Generator[None]:
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                ["cache-invalidate:public"],
            )
        yield
    finally:
        other.close()


def test_a_503_purges_the_failed_surface_again_and_the_other_once(
    backends, worker, caplog
):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty", "redirects")

    worker.run()
    assert backends.take() == ["loyalty", "redirects"]
    assert _pending() == {"loyalty:nuxt"}
    assert worker.waiting == 0

    worker.sweep_and_run()
    assert backends.take() == ["loyalty"]
    assert _pending() == set()
    assert worker.sweep() == 0
    assert _errors(caplog) == []


def test_writes_and_sweeps_in_an_outage_leave_one_task_waiting(
    backends, worker
):
    """Each retry used to free the flag of an edit's task, so every write
    after it queued one more, for as long as writes went on."""
    backends.storefront_answers(503)
    _edit("loyalty")

    for _ in range(6):
        worker.run()
        _edit("redirects", "loyalty")
        assert worker.sweep() == 0
        assert worker.waiting == 1

    backends.answers.clear()
    backends.take()
    worker.run()
    assert backends.take() == ["loyalty", "redirects"]
    assert worker.sweep() == 0


def test_an_edit_late_in_an_outage_is_purged_after_it(backends, worker):
    """It used to get one attempt and no retry: its surface had failed
    before, and the retries for that were over."""
    backends.storefront_answers(503)
    _edit("loyalty")
    worker.run()
    for _ in range(8):
        worker.sweep_and_run()

    _edit("loyalty", "redirects")
    worker.run()
    backends.answers.clear()
    backends.take()
    worker.sweep_and_run()

    assert backends.take() == ["loyalty", "redirects"]
    assert _pending() == set()


def test_a_run_that_finds_another_at_work_leaves_the_set_to_the_sweep(
    backends, worker
):
    """Two runs of a store used to be able to undo each other's record of
    what failed."""
    _edit("loyalty")

    with _another_session_purges():
        worker.run()
        assert backends.take() == []
        assert _pending() == {"loyalty"}
        # An edit queues its own task, as ever.
        _edit("redirects")
        assert worker.waiting == 1
        worker.run()
        assert _pending() == {"loyalty", "redirects"}

    worker.sweep_and_run()
    assert backends.take() == ["loyalty", "redirects"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("ends", ["well", "with an error"])
def test_the_lock_is_released_however_the_run_ends(backends, worker, ends):
    """Outside a transaction, where the lock is the session's."""
    with mock.patch.object(
        CacheService,
        "purge",
        side_effect=ValueError if ends == "with an error" else None,
        return_value=mock.Mock(
            failed_surfaces=[], django_headline=0, nuxt_headline=0
        ),
    ) as purge:
        _edit("loyalty")
        TASK.apply()
    purge.assert_called_once_with(["loyalty"])

    other = connection.copy()
    try:
        with other.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                ["cache-invalidate:public"],
            )
            assert cursor.fetchone() == (True,)
    finally:
        other.close()


@pytest.mark.parametrize("method", ["claim_set", "return_claim"])
def test_a_task_that_met_no_redis_leaves_its_work_to_the_sweep(
    backends, worker, method
):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty")
    worker.waiting = 0
    with mock.patch.object(
        cache, method, side_effect=RedisConnectionError("away")
    ):
        assert TASK.apply().state == "FAILURE"

    backends.answers.clear()
    backends.take()
    worker.sweep_and_run()
    assert backends.take() == ["loyalty"]
    assert worker.sweep() == 0


@contextmanager
def _redis_away() -> Generator[None]:
    with mock.patch.object(
        cache, "add_to_set", side_effect=RedisConnectionError("away")
    ):
        yield


@pytest.fixture
def carried():
    """The messages of edits made while Redis was away."""
    with mock.patch.object(
        core_tasks.add_purge_names_task, "apply_async"
    ) as publish:
        yield publish


def test_an_edit_made_while_redis_is_away_is_purged_when_it_is_back(
    backends, worker, carried, caplog
):
    with _redis_away():
        _edit("loyalty")
    assert (worker.waiting, worker.sweep()) == (0, 0)
    assert _errors(caplog) == []

    carried.assert_called_once()
    task = core_tasks.add_purge_names_task
    assert task.apply(carried.call_args.kwargs["args"]).successful()
    worker.run()

    assert backends.take() == ["loyalty"]
    assert _pending() == set()


def test_pages_queued_while_redis_is_away_are_purged_when_it_is_back(
    backends, worker, carried, caplog
):
    with _redis_away():
        page_purge.QUEUE.add(["/blog/post/1/x"])
    assert worker.waiting == 0
    carried.assert_called_once()

    task = core_tasks.add_purge_names_task
    assert task.apply(carried.call_args.kwargs["args"]).successful()
    assert cache.set_members(page_purge.QUEUE.key) == {"/blog/post/1/x"}
    worker.run()

    # The surface's patterns, then its pages.
    assert backends.take() == ["other", "other"]
    assert page_purge.QUEUE.claim() == []
    assert _errors(caplog) == []


def test_redis_away_for_over_ten_minutes_is_one_error(
    backends, worker, carried, caplog
):
    task = core_tasks.add_purge_names_task
    with _redis_away():
        page_purge.QUEUE.add(["/blog/post/1/x"])
        with mock.patch.object(task, "retry", wraps=task.retry) as retry:
            result = task.apply(carried.call_args.kwargs["args"])

    waits = [call.kwargs["countdown"] for call in retry.call_args_list]
    # The last call finds no retry left.
    assert waits[:-1] == [5, 10, 20, 40, *repeat(60, 9)]
    assert sum(waits[:-1]) == 615
    assert result.state == "FAILURE"
    (error,) = _errors(caplog)
    assert (
        "Cache auto-invalidation could not be queued for "
        "surfaces=['/blog/post/1/x', 'blog_posts'] schema=public; the write "
        "succeeded and these surfaces stay stale until their TTL expires or "
        "an operator purges them"
    ) in error


def test_a_worker_killed_in_a_purge_leaves_its_work_to_the_sweep(
    backends, worker
):
    backends.answers["redirects"] = iter([SystemExit("killed")])
    _edit("loyalty", "redirects")
    with pytest.raises(SystemExit):
        invalidation.run_queued_purge()
    assert _pending() == set()
    worker.waiting = 0

    backends.take()
    worker.sweep_and_run()
    assert backends.take() == ["loyalty", "redirects"]


def test_a_lost_task_costs_its_flag_s_life_and_not_the_work(backends, worker):
    """The message was lost, or the task failed before its body ran (the
    database away in ``TenantTask``): the flag stays, and edits find it."""
    _edit("loyalty")
    worker.waiting = 0
    _edit("redirects")
    assert worker.waiting == 0
    assert worker.sweep() == 0

    _flag_expires()
    worker.sweep_and_run()
    assert backends.take() == ["loyalty", "redirects"]


def test_a_sweep_killed_before_it_published_is_made_up_for(backends, worker):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty")
    worker.run()
    with (
        mock.patch.object(TASK, "apply_async", side_effect=SystemExit),
        pytest.raises(SystemExit),
    ):
        invalidation.queue_owed_purges()
    assert worker.sweep() == 0

    _flag_expires()
    worker.sweep_and_run()
    assert _pending() == set()


def test_a_sweep_without_redis_is_skipped_with_a_warning(worker, caplog):
    with mock.patch.object(
        cache, "has_claimable", side_effect=RedisConnectionError("away")
    ):
        assert worker.sweep() == 0

    assert _errors(caplog) == []
    assert "The sweep of owed cache purges was skipped: away" in caplog.text


def test_the_sweep_runs_every_minute():
    entry = django_settings.CELERY_BEAT_SCHEDULE["queue-owed-cache-purges"]
    assert entry["task"] == core_tasks.fanout_queue_owed_cache_purges.name
    assert entry["schedule"] == django_settings.SCHEDULE_PRESETS["every_minute"]


def test_a_slow_surface_keeps_no_other_from_its_turn(backends, worker):
    backends.answers["loyalty"] = repeat(SLOW)
    _edit("loyalty", "redirects")

    worker.run()
    assert backends.take() == ["loyalty", "redirects"]
    assert _pending() == {"loyalty:nuxt"}

    _edit("redirects", "pay_way")
    worker.run()
    assert sorted(backends.take()) == [
        "loyalty",
        "pay_way",
        "redirects",
        "shipping",
    ]
    assert _pending() == {"loyalty:nuxt"}


def test_a_full_purge_asks_every_surface_after_a_slow_one(backends):
    backends.storefront_answers(SLOW)
    CacheService.purge_all()
    slow = backends.take()

    backends.answers.clear()
    CacheService.purge_all()
    assert slow == backends.take()


def test_a_backend_that_refuses_the_connection_is_left_out_of_the_run(
    backends, worker
):
    backends.storefront_answers(REFUSED)
    _edit("loyalty", "products", "redirects")

    worker.run()
    assert backends.take() == ["loyalty", "gateway", "gateway"]
    assert _pending() == {
        "categories:nuxt",
        "loyalty:nuxt",
        "products:nuxt",
        "redirects:nuxt",
    }

    # The next run asks it again.
    backends.answers = {"gateway": repeat(REFUSED)}
    _edit("products")
    worker.run()
    assert sorted(backends.take()) == [
        "categories",
        "gateway",
        "loyalty",
        "products",
        "redirects",
    ]
    assert _pending() == {"categories:gateway", "products:gateway"}


def test_only_a_connection_that_was_not_made_is_no_connection():
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        with pytest.raises(requests.ReadTimeout) as slow:
            requests.post(url, timeout=0.1)
    with pytest.raises(requests.ConnectionError) as refused:
        requests.post(url, timeout=0.1)

    with pytest.raises(requests.exceptions.InvalidURL) as invalid:
        requests.post("http://", timeout=0.1)

    assert request_failure(invalid.value) is PurgeFailure.REFUSED
    assert request_failure(slow.value) is PurgeFailure.MAY_PASS
    assert request_failure(refused.value) is PurgeFailure.NO_CONNECTION
    assert (
        request_failure(requests.ConnectTimeout("no answer"))
        is PurgeFailure.NO_CONNECTION
    )
    assert (
        request_failure(requests.ConnectionError("reset by peer"))
        is PurgeFailure.MAY_PASS
    )


def test_an_outage_is_one_error_after_two_minutes(
    backends, worker, clock, caplog
):
    backends.storefront_answers(503)
    _edit("loyalty")
    worker.run()
    for _ in range(2):
        clock.return_value += 60
        worker.sweep_and_run()
    assert _errors(caplog) == []

    for _ in range(4):
        clock.return_value += 60
        worker.sweep_and_run()
    assert _errors(caplog) == [_outage("nuxt", 180, "loyalty:nuxt")]


def test_each_backend_s_outage_is_an_error_of_its_own(
    backends, worker, clock, caplog
):
    """One count for the whole store used to hide the second outage."""
    backends.answers["gateway"] = repeat(503)
    _edit("products")
    worker.run()
    clock.return_value += 130
    worker.sweep_and_run()
    assert _errors(caplog) == [
        _outage("gateway", 130, "categories:gateway", "products:gateway")
    ]

    backends.storefront_answers(503)
    _edit("loyalty")
    worker.run()
    clock.return_value += 130
    worker.sweep_and_run()
    assert _errors(caplog)[1:] == [_outage("nuxt", 130, "loyalty:nuxt")]


def test_the_next_outage_of_a_backend_is_an_error_again(
    backends, worker, clock, caplog
):
    """Also while another backend stays away, so the set is never empty."""
    backends.answers["gateway"] = repeat(503)
    _edit("products")
    worker.run()
    clock.return_value += 130
    worker.sweep_and_run()
    caplog.clear()

    for _ in range(2):
        backends.answers["loyalty"] = iter([503, 503])
        _edit("loyalty")
        worker.run()
        clock.return_value += 130
        worker.sweep_and_run()
        worker.sweep_and_run()
        assert _pending() == {"categories:gateway", "products:gateway"}

    assert _errors(caplog) == [_outage("nuxt", 130, "loyalty:nuxt")] * 2


def test_new_work_that_fails_is_no_old_outage(backends, worker, clock, caplog):
    """The age is the work's own: each surface here failed once."""
    for code in ("loyalty", "redirects", "pay_way"):
        backends.answers = {code: iter([503])}
        _edit(code)
        worker.run()
        clock.return_value += 100

    assert _errors(caplog) == []


def test_a_failing_gateway_is_asked_again_and_the_storefront_is_not(
    backends, worker
):
    backends.answers["gateway"] = repeat(503)
    _edit("products")
    worker.run()
    first = backends.take()
    assert [first.count(c) for c in ("products", "categories", "gateway")] == [
        1,
        1,
        2,
    ]
    assert _pending() == {"categories:gateway", "products:gateway"}

    _edit("redirects")
    worker.run()
    assert sorted(backends.take()) == ["gateway", "gateway", "redirects"]

    backends.answers.clear()
    worker.sweep_and_run()
    assert backends.take() == ["gateway", "gateway"]
    assert _pending() == set()


@pytest.mark.parametrize("status", [401, 404])
def test_an_answer_no_later_purge_can_change_is_one_error_and_dropped(
    backends, worker, caplog, status
):
    backends.answers["gateway"] = repeat(status)
    _edit("products")
    worker.run()

    assert _errors(caplog) == [
        _refused("categories:gateway", "products:gateway")
    ]
    assert worker.sweep() == 0

    backends.take()
    _edit("redirects")
    worker.run()
    assert backends.take() == ["redirects"]


@pytest.mark.parametrize("body", [b"<html>", b"[]", b'{"matched": null}'])
def test_an_answer_that_cannot_be_read_is_one_error_and_dropped(
    backends, worker, caplog, body
):
    backends.body = body
    _edit("loyalty")
    worker.run()

    assert backends.take() == ["loyalty"]
    assert _errors(caplog) == [_refused("loyalty:nuxt")]
    assert worker.sweep() == 0


@pytest.mark.parametrize("body", [b"<html>", b"[]", b'{"removed": null}'])
def test_a_gateway_answer_that_cannot_be_read_is_refused(backends, body):
    backends.body = body
    assert gateway_client.invalidate_feeds().failure is PurgeFailure.REFUSED


def test_a_store_without_a_domain_is_one_error_and_dropped(
    backends, worker, caplog
):
    _edit("loyalty", "redirects")
    with mock.patch.object(
        nuxt_client,
        "_current_tenant_host",
        side_effect=nuxt_client.StoreHostUnresolvedError("public"),
    ):
        worker.run()

    assert backends.calls == []
    assert _errors(caplog) == [_refused("loyalty:nuxt", "redirects:nuxt")]
    assert worker.sweep() == 0


@pytest.mark.parametrize(
    "missing", ["AGENT_GATEWAY_INTERNAL_URL", "NUXT_INTERNAL_BASE_URL"]
)
def test_a_backend_that_is_not_configured_is_owed_nothing(
    backends, worker, settings, caplog, missing
):
    setattr(settings, missing, "")
    _edit("products")

    worker.run()

    assert worker.sweep() == 0
    assert _errors(caplog) == []


@pytest.mark.parametrize("failing", ["pay_way", "shipping"])
def test_only_the_failed_one_of_a_surface_and_its_related_goes_again(
    backends, worker, failing
):
    """``pay_way`` purges ``shipping`` with it, though ``shipping`` was never
    queued by name: either one failing is purged again alone."""
    backends.answers[failing] = iter([503])
    _edit("pay_way")

    worker.run()
    assert backends.take() == ["pay_way", "shipping"]
    worker.sweep_and_run()
    assert backends.take() == [failing]


def test_a_surface_whose_django_cache_failed_is_purged_whole_again(
    backends, worker
):
    """The storefront fills its copy from Django's, so what it rendered
    since then is stale too."""
    patterns = len(get_surface("shipping").django_patterns)
    stub = mock.Mock()
    stub.keys.side_effect = [
        RedisConnectionError("away"),
        *repeat([], 2 * patterns - 1),
    ]
    _edit("shipping")

    with mock.patch.object(cache_service, "cache_instance", stub):
        worker.run()
        assert _pending() == {"shipping"}
        worker.sweep_and_run()

    assert stub.keys.call_count == 2 * patterns
    assert backends.take() == ["shipping", "shipping"]
    assert _pending() == set()


def test_a_bug_in_the_django_purge_is_one_error_and_dropped(
    backends, worker, caplog
):
    stub = mock.Mock()
    stub.keys.side_effect = ValueError("a bug")
    _edit("shipping")

    with mock.patch.object(cache_service, "cache_instance", stub):
        worker.run()

    assert _errors(caplog) == [_refused("shipping:django")]
    assert worker.sweep() == 0


@pytest.mark.parametrize(
    ("cause", "failure"),
    [
        (OperationalError("connection lost"), PurgeFailure.MAY_PASS),
        (None, PurgeFailure.REFUSED),
    ],
    ids=["database-away", "no-primary-domain"],
)
def test_an_unresolved_store_host_may_pass_only_for_a_database_outage(
    backends, cause, failure
):
    error = nuxt_client.StoreHostUnresolvedError("acme")
    error.__cause__ = cause

    with mock.patch.object(
        nuxt_client, "_current_tenant_host", side_effect=error
    ):
        answer = nuxt_client.request_purge(["cache:nitro:handlers:x*"])

    assert answer.failure is failure
    assert backends.calls == []


def test_a_queued_page_the_storefront_refused_is_purged_again(backends, worker):
    # The first request purges the surface's patterns, the second its pages.
    backends.answers["other"] = iter([200, 503])
    page_purge.QUEUE.add(["/blog/post/1/x"])

    worker.run()
    worker.sweep_and_run()

    assert backends.calls == ["other"] * 4
    assert page_purge.QUEUE.claim() == []
    assert _pending() == set()


def test_the_audit_names_the_gateway_s_error_and_skips_a_vain_repeat(
    backends, worker
):
    backends.answers["gateway"] = iter([503, 503, 503, 503, 503, 200])
    _edit("products")
    worker.run()
    row = CachePurgeLog.objects.get()
    assert [
        entry["gateway_error"][:3]
        for entry in row.detail
        if entry["code"] in ("products", "categories")
    ] == ["503", "503"]

    # Both fail again, then one of the two succeeds, then the last.
    worker.sweep_and_run()
    assert CachePurgeLog.objects.count() == 1
    worker.sweep_and_run()
    assert CachePurgeLog.objects.count() == 2
    worker.sweep_and_run()
    assert CachePurgeLog.objects.count() == 3
    assert _pending() == set()


def test_a_repeat_purges_the_edge_only_for_pages_that_went(backends, worker):
    with mock.patch.object(edge, "schedule_purge") as schedule:
        backends.storefront_answers(503)
        backends.answers["gateway"] = iter([503] * 2)
        _edit("products")
        worker.run()
        schedule.assert_called_once_with()

        worker.sweep_and_run()
        schedule.assert_called_once_with()

        backends.answers.clear()
        worker.sweep_and_run()
        assert schedule.call_count == 2

        backends.answers["gateway"] = iter([503])
        _edit("products")
        worker.run()
        assert schedule.call_count == 3
        assert _pending() == {"products:gateway"}
        worker.sweep_and_run()
        assert schedule.call_count == 3
