"""What a batched purge could not do waits in its set for the next task.

The batched purge used to settle its whole claim and end as a success, so an
edit made while the storefront was restarting stayed invisible until the
cache's TTL ran out. The fakes stand where ``requests.post`` and the broker
do: the clients, ``CacheService``, the task and the Redis keys are real.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from itertools import repeat
from unittest import mock

import pytest
import requests
from django.core.cache import cache
from django.db.utils import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError

from blog import page_purge
from core import tasks as core_tasks
from core.cache import edge, invalidation
from core.cache import nuxt as nuxt_client
from core.cache import service as cache_service
from core.cache.backends import PurgeFailure
from core.cache.models import CachePurgeLog
from core.cache.registry import get_surface

pytestmark = pytest.mark.django_db

STOREFRONT = "http://storefront.test"
GATEWAY = "http://gateway.test"
TASK = core_tasks.invalidate_cache_surfaces_task


class Backends:
    """The storefront's and the gateway's purge endpoints. Storefront calls
    are recorded by the surface whose patterns they name, gateway calls as
    ``gateway``; each answers 200 unless ``answers`` says otherwise. ``None``
    is no answer."""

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
        #: Called once, during the first request.
        self.meanwhile: Callable[[], None] | None = None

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
        status = next(self.answers.get(name, repeat(200)), 200)
        if meanwhile := self.meanwhile:
            self.meanwhile = None
            meanwhile()
        if status is None:
            raise requests.ConnectTimeout("no answer")
        response = requests.Response()
        response.status_code = status
        response.url = url
        response._content = b'{"matched": 1, "deleted": 1, "removed": 1}'
        return response

    def all_answer(self, status: int | None) -> None:
        """Every surface of the storefront answers *status* from now on."""
        self.answers = {code: repeat(status) for code in self.CODES}

    def take(self) -> list[str]:
        calls, self.calls = self.calls, []
        return calls


class Broker:
    """The messages of the purge task, run when a test says so."""

    def __init__(self) -> None:
        self.waiting: list[str] = []
        self.delays: list[int] = []

    def publish(self, *args, task_id, countdown, **options) -> None:
        self.waiting.append(task_id)
        self.delays.append(countdown)

    def run_next(self) -> str:
        task_id = self.waiting.pop(0)
        self.deliver(task_id)
        return task_id

    @staticmethod
    def deliver(task_id: str) -> None:
        result = TASK.apply(task_id=task_id)
        assert result.successful(), result.traceback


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
def broker():
    fake = Broker()
    with mock.patch.object(TASK, "apply_async", fake.publish):
        yield fake


def _edit(*codes: str) -> None:
    for code in codes:
        invalidation.mark_surface_stale(code)


def _waiting() -> set[str]:
    return set(cache.set_members(invalidation._PENDING_KEY))


def _errors(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def _refused(*names: str) -> str:
    return (
        f"Cache surfaces={list(names)} schema=public could not be purged and "
        "a retry cannot fix it; they stay stale until their TTL expires"
    )


def test_a_503_purges_the_failed_surface_again_and_the_other_once(
    backends, broker, caplog
):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty", "redirects")

    broker.run_next()
    assert backends.take() == ["loyalty", "redirects"]
    assert _waiting() == {"loyalty:nuxt"}

    broker.run_next()
    assert backends.take() == ["loyalty"]
    assert _waiting() == set()
    assert broker.waiting == []
    assert _errors(caplog) == []


def test_edits_join_the_retry_that_waits_and_queue_nothing(backends, broker):
    """Each retry used to free the flag of an edit's task, so every write
    after it queued one more, for as long as writes went on."""
    backends.all_answer(503)
    _edit("loyalty")

    for _ in range(6):
        broker.run_next()
        _edit("redirects", "loyalty")
        assert len(broker.waiting) == 1
    assert len(broker.delays) == 7

    backends.answers.clear()
    backends.take()
    broker.run_next()
    assert backends.take() == ["loyalty", "redirects"]
    assert broker.waiting == []


def test_a_task_delivered_twice_leaves_the_flag_of_the_one_that_waits(
    backends, broker
):
    _edit("loyalty")
    first = broker.run_next()
    _edit("loyalty")
    assert len(broker.waiting) == 1

    broker.deliver(first)
    _edit("redirects")

    assert len(broker.waiting) == 1


def test_two_runs_at_once_that_fail_leave_one_task_and_their_work(
    backends, broker
):
    backends.all_answer(503)
    _edit("loyalty")

    def another_run() -> None:
        _edit("redirects")
        broker.run_next()

    backends.meanwhile = another_run
    broker.run_next()

    # The inner run also took what the outer one had in flight.
    assert backends.take() == ["loyalty", "loyalty", "redirects"]
    assert _waiting() == {"loyalty:nuxt", "redirects:nuxt"}
    assert len(broker.waiting) == 1


def test_an_edit_between_the_flag_and_the_claim_queues_a_task(backends, broker):
    _edit("loyalty")
    claim = cache.claim_set

    def claim_after_an_edit(key, timeout):
        _edit("redirects")
        return claim(key, timeout)

    with mock.patch.object(cache, "claim_set", claim_after_an_edit):
        broker.run_next()

    assert backends.take() == ["loyalty", "redirects"]
    assert len(broker.waiting) == 1
    broker.run_next()
    assert backends.take() == []
    assert broker.waiting == []


def test_a_surface_that_fails_while_another_run_purged_it_keeps_waiting(
    backends, broker
):
    """Run A purges ``loyalty``, which is edited while A goes on; run B fails
    it; A ends last and must not drop B's failure with its own claim."""
    backends.answers["loyalty"] = iter([200, 503])
    _edit("loyalty", "redirects")

    def edited_and_failed() -> None:
        _edit("loyalty")
        broker.run_next()

    backends.meanwhile = edited_and_failed
    broker.run_next()

    assert backends.take() == ["loyalty", "loyalty", "redirects", "redirects"]
    assert _waiting() == {"loyalty:nuxt"}
    broker.run_next()
    assert backends.take() == ["loyalty"]
    assert _waiting() == set()


def test_an_outage_waits_longer_each_time_and_is_one_error(
    backends, broker, caplog
):
    backends.all_answer(503)
    _edit("loyalty")

    for failed_runs in range(1, 9):
        broker.run_next()
        assert len(_errors(caplog)) == (1 if failed_runs >= 5 else 0)

    # The edit's own delay, then one after each failure.
    assert broker.delays == [10, 10, 20, 40, 60, 60, 60, 60, 60]
    assert _errors(caplog) == [
        (
            "Cache surfaces=['loyalty:nuxt'] schema=public are still stale "
            "after 5 purges; they are purged again every 60 seconds until it "
            "succeeds"
        )
    ]


def test_an_edit_late_in_an_outage_is_purged_after_it(backends, broker):
    """It used to get one attempt and no retry: its surface had failed
    before, and the retries for that were over."""
    backends.all_answer(503)
    _edit("loyalty")
    for _ in range(8):
        broker.run_next()

    _edit("loyalty", "redirects")
    broker.run_next()
    backends.answers.clear()
    backends.take()
    broker.run_next()

    assert backends.take() == ["loyalty", "redirects"]
    assert _waiting() == set()


def test_the_next_outage_starts_over(backends, broker, caplog):
    for _ in range(2):
        backends.all_answer(503)
        _edit("loyalty")
        for _ in range(5):
            broker.run_next()
        backends.answers.clear()
        broker.run_next()
        assert broker.waiting == []

    assert broker.delays == [10, 10, 20, 40, 60, 60] * 2
    assert len(_errors(caplog)) == 2


def test_what_goes_back_lives_as_long_as_the_first_failure_allows(
    backends, broker, settings
):
    lifetime = settings.DEFERRED_WORK_SET_TTL_SECONDS
    backends.all_answer(503)
    _edit("loyalty")
    broker.run_next()
    assert cache.seconds_left(invalidation._PENDING_KEY) == pytest.approx(
        lifetime, abs=60
    )

    cache.touch(invalidation._FAILED_RUNS_KEY, 500)
    broker.run_next()
    assert cache.seconds_left(invalidation._PENDING_KEY) == pytest.approx(
        500, abs=60
    )

    # An edit made during the purge is not given the shorter life.
    backends.meanwhile = lambda: _edit("redirects")
    broker.run_next()
    assert _waiting() == {"loyalty:nuxt", "redirects"}
    assert cache.seconds_left(invalidation._PENDING_KEY) == pytest.approx(
        lifetime, abs=60
    )


def test_a_failing_gateway_is_asked_again_and_the_storefront_is_not(
    backends, broker
):
    backends.answers["gateway"] = repeat(503)
    _edit("products")
    broker.run_next()
    first = backends.take()
    assert [first.count(c) for c in ("products", "categories", "gateway")] == [
        1,
        1,
        2,
    ]
    assert _waiting() == {"categories:gateway", "products:gateway"}

    _edit("redirects")
    broker.run_next()
    assert sorted(backends.take()) == ["gateway", "gateway", "redirects"]

    backends.answers.clear()
    broker.run_next()
    assert backends.take() == ["gateway", "gateway"]
    assert broker.waiting == []


@pytest.mark.parametrize("status", [401, 404])
def test_an_answer_no_retry_can_change_is_one_error_and_dropped(
    backends, broker, caplog, status
):
    backends.answers["gateway"] = repeat(status)
    _edit("products")
    broker.run_next()

    assert _errors(caplog) == [
        _refused("products:gateway", "categories:gateway")
    ]
    assert _waiting() == set()
    assert broker.waiting == []

    backends.take()
    _edit("redirects")
    broker.run_next()
    assert backends.take() == ["redirects"]


def test_a_store_without_a_domain_is_one_error_and_dropped(
    backends, broker, caplog
):
    _edit("loyalty", "redirects")
    with mock.patch.object(
        nuxt_client,
        "_current_tenant_host",
        side_effect=nuxt_client.StoreHostUnresolvedError("public"),
    ):
        broker.run_next()

    assert backends.calls == []
    assert _errors(caplog) == [_refused("loyalty:nuxt", "redirects:nuxt")]
    assert _waiting() == set()


@pytest.mark.parametrize(
    "missing", ["AGENT_GATEWAY_INTERNAL_URL", "NUXT_INTERNAL_BASE_URL"]
)
def test_a_backend_that_is_not_configured_is_owed_nothing(
    backends, broker, settings, caplog, missing
):
    setattr(settings, missing, "")
    _edit("products")

    broker.run_next()

    assert _waiting() == set()
    assert broker.waiting == []
    assert _errors(caplog) == []


def test_a_backend_that_gave_no_answer_is_not_asked_again_in_the_run(
    backends, broker
):
    backends.all_answer(None)
    _edit("loyalty", "pay_way", "products", "redirects")

    broker.run_next()

    storefront = [name for name in backends.calls if name != "gateway"]
    assert len(storefront) == 1
    assert backends.calls.count("gateway") == 2
    assert _waiting() >= {
        "categories:nuxt",
        "loyalty:nuxt",
        "pay_way:nuxt",
        "products:nuxt",
        "redirects:nuxt",
        "shipping:nuxt",
    }

    backends.answers.clear()
    waiting = _waiting()
    backends.take()
    broker.run_next()
    assert len(backends.take()) == len(waiting)
    assert _waiting() == set()


def test_a_gateway_that_gave_no_answer_is_not_asked_again_in_the_run(
    backends, broker
):
    backends.answers["gateway"] = repeat(None)
    _edit("products")

    broker.run_next()

    assert backends.calls.count("gateway") == 1
    assert _waiting() == {"categories:gateway", "products:gateway"}


@pytest.mark.parametrize("failing", ["pay_way", "shipping"])
def test_only_the_failed_one_of_a_surface_and_its_related_goes_again(
    backends, broker, failing
):
    """``pay_way`` purges ``shipping`` with it, though ``shipping`` was never
    queued by name: either one failing is purged again alone."""
    backends.answers[failing] = iter([503])
    _edit("pay_way")

    broker.run_next()
    assert backends.take() == ["pay_way", "shipping"]
    broker.run_next()
    assert backends.take() == [failing]


def test_a_surface_whose_django_cache_failed_is_purged_whole_again(
    backends, broker
):
    """The storefront fills its copy from Django's, so what it rendered
    since then is stale too."""
    stub = mock.Mock()
    stub.keys.side_effect = [RedisConnectionError("away"), *repeat([], 20)]
    _edit("shipping")

    with mock.patch.object(cache_service, "cache_instance", stub):
        broker.run_next()
        assert stub.keys.call_count == 1
        # What failed, not that the other patterns were left untried.
        assert CachePurgeLog.objects.get().detail[0]["django_error"] == "away"
        assert _waiting() == {"shipping"}
        broker.run_next()

    assert stub.keys.call_count == 1 + len(
        get_surface("shipping").django_patterns
    )
    assert backends.take() == ["shipping", "shipping"]
    assert _waiting() == set()


def test_a_bug_in_the_django_purge_is_one_error_and_dropped(
    backends, broker, caplog
):
    stub = mock.Mock()
    stub.keys.side_effect = ValueError("a bug")
    _edit("shipping")

    with mock.patch.object(cache_service, "cache_instance", stub):
        broker.run_next()

    assert _errors(caplog) == [_refused("shipping:django")]
    assert _waiting() == set()


@pytest.mark.parametrize(
    ("method", "purges"),
    # Away at the claim, nothing was purged; away when what failed goes back,
    # the retry finds the claim in flight and purges it again.
    [("claim_set", ["loyalty"]), ("return_claim", ["loyalty", "loyalty"])],
)
def test_redis_being_away_retries_the_task_and_loses_nothing(
    backends, broker, method, purges
):
    backends.answers["loyalty"] = iter([503] if len(purges) == 2 else [])
    _edit("loyalty")
    real = getattr(cache, method)
    outage = iter([RedisConnectionError("away")])

    def away_once(*args, **kwargs):
        for error in outage:
            raise error
        return real(*args, **kwargs)

    task_id = broker.waiting.pop()
    with mock.patch.object(cache, method, away_once):
        # An eager retry runs inside ``apply``.
        with mock.patch.object(TASK, "retry", wraps=TASK.retry) as retry:
            broker.deliver(task_id)

    assert retry.call_count == 1
    assert backends.calls == purges
    assert _waiting() == set()
    assert cache.claim_set(invalidation._PENDING_KEY, 60) == frozenset()


@pytest.mark.parametrize(
    ("cause", "failure"),
    [
        (OperationalError("connection lost"), PurgeFailure.UNAVAILABLE),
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


def test_a_queued_page_the_storefront_refused_is_purged_again(backends, broker):
    # The first request purges the surface's patterns, the second its pages.
    backends.answers["other"] = iter([200, 503])
    page_purge.QUEUE.add(["/blog/post/1/x"])

    broker.run_next()
    broker.run_next()

    assert backends.calls == ["other"] * 4
    assert page_purge.QUEUE.claim() == []
    assert _waiting() == set()


def test_the_edge_is_purged_once_the_storefront_dropped_its_pages(
    backends, broker
):
    with mock.patch.object(edge, "schedule_purge") as schedule:
        backends.all_answer(503)
        _edit("products")
        broker.run_next()
        schedule.assert_not_called()

        backends.answers = {"gateway": iter([503])}
        _edit("products")
        broker.run_next()
        schedule.assert_called_once_with()

        assert _waiting() == {"products:gateway"}
        broker.run_next()
        schedule.assert_called_once_with()
