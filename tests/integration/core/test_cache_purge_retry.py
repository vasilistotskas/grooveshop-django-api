"""A surface the storefront or the gateway could not purge is purged again.

The batched purge used to settle its whole claim and end as a success, so an
edit made while the storefront was restarting stayed invisible until the
cache's TTL ran out. The fake stands where ``requests.post`` does: the
clients, ``CacheService``, the Redis sets and Celery's retries are real.
"""

from __future__ import annotations

import logging
from itertools import repeat
from unittest import mock

import pytest
import requests
from django.core.cache import caches
from django.db.utils import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError

from blog import page_purge
from core import tasks as core_tasks
from core.cache import invalidation
from core.cache import nuxt as nuxt_client
from core.cache import service as cache_service
from core.cache.registry import get_surface
from core.exceptions import CacheSurfacesPurgeFailed

pytestmark = pytest.mark.django_db

STOREFRONT = "http://storefront.test"
GATEWAY = "http://gateway.test"

#: A first try and ``max_retries`` retries.
SERIES = 6


class Backends:
    """The storefront's and the gateway's purge endpoints. Storefront calls
    are recorded by the surface whose patterns they name, gateway calls as
    ``gateway``; each answers 200 unless ``answers`` says otherwise."""

    CODES = ("loyalty", "redirects", "pay_way", "shipping", "page_config")

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answers = {}

    def post(self, url, *, json, headers, timeout):
        if url.startswith(GATEWAY):
            name = "gateway"
        else:
            patterns = json["patterns"]
            name = next(
                (
                    code
                    for code in self.CODES
                    if list(get_surface(code).nuxt_patterns) == patterns
                ),
                "other",
            )
        self.calls.append(name)
        response = requests.Response()
        response.status_code = next(self.answers.get(name, repeat(200)), 200)
        response.url = url
        response._content = b'{"matched": 1, "deleted": 1, "removed": 1}'
        return response


@pytest.fixture
def backends(settings):
    settings.NUXT_INTERNAL_BASE_URL = STOREFRONT
    settings.NUXT_CACHE_PURGE_TOKEN = "token"
    settings.AGENT_GATEWAY_INTERNAL_URL = GATEWAY
    settings.AGENT_GATEWAY_INTERNAL_SECRET = "secret"
    settings.DISABLE_CACHE = False
    # An eager retry runs inside ``apply`` only when its ``Retry`` is not
    # raised out of it.
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    fake = Backends()
    with mock.patch("requests.post", fake.post):
        yield fake


def _edit(*codes: str) -> None:
    """A commit that made ``codes`` stale, its task left in the queue."""
    with mock.patch.object(
        core_tasks.invalidate_cache_surfaces_task, "apply_async"
    ):
        for code in codes:
            invalidation.mark_surface_stale(code)


def _run_task() -> None:
    """The queued task and every retry it makes, as a worker would."""
    result = core_tasks.invalidate_cache_surfaces_task.apply()
    assert result.successful(), result.traceback


def _waiting() -> set[str]:
    return set(invalidation.cache.set_members(invalidation._FAILED_KEY))


def _errors(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "core.cache.invalidation"
        and record.levelno == logging.ERROR
    ]


def test_a_503_purges_the_failed_surface_again_and_the_other_once(
    backends, caplog
):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty", "redirects")

    _run_task()

    assert backends.calls == ["loyalty", "redirects", "loyalty"]
    assert _waiting() == set()
    assert _errors(caplog) == []


def test_the_limit_ends_in_one_error_and_later_edits_start_no_retries(
    backends, caplog
):
    backends.answers["loyalty"] = repeat(503)
    _edit("loyalty")

    _run_task()

    assert backends.calls == ["loyalty"] * SERIES
    assert _waiting() == {"loyalty"}
    assert _errors(caplog) == [
        (
            "Cache surfaces=['loyalty'] schema=public could not be purged and "
            "are not retried; they stay stale until a later purge or their TTL"
        )
    ]

    # Another edit's purge takes it along once, and so does an edit of the
    # surface itself.
    for codes in (["redirects"], ["loyalty"]):
        backends.calls.clear()
        _edit(*codes)
        _run_task()
        assert sorted(backends.calls) == sorted({"loyalty", *codes})
    assert len(_errors(caplog)) == 1
    assert _waiting() == {"loyalty"}

    # Back: the next purge clears it, and a new failure is retried again.
    backends.calls.clear()
    del backends.answers["loyalty"]
    _edit("redirects")
    _run_task()
    assert sorted(backends.calls) == ["loyalty", "redirects"]
    assert _waiting() == set()

    backends.calls.clear()
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty")
    _run_task()
    assert backends.calls == ["loyalty", "loyalty"]


@pytest.mark.parametrize("status", [401, 404])
def test_an_answer_no_retry_can_change_is_not_retried(backends, caplog, status):
    backends.answers["loyalty"] = iter([status])
    _edit("loyalty")

    _run_task()

    assert backends.calls == ["loyalty"]
    assert _waiting() == {"loyalty"}
    assert len(_errors(caplog)) == 1


@pytest.mark.parametrize(
    "missing", ["AGENT_GATEWAY_INTERNAL_URL", "NUXT_INTERNAL_BASE_URL"]
)
def test_a_backend_that_is_not_configured_keeps_nothing_waiting(
    backends, settings, caplog, missing
):
    setattr(settings, missing, "")
    _edit("products")

    with mock.patch.object(
        core_tasks.invalidate_cache_surfaces_task, "retry"
    ) as retry:
        _run_task()

    retry.assert_not_called()
    assert _waiting() == set()
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    ("status", "gateway_calls"),
    # ``products`` and ``categories`` each ask the gateway.
    [(503, 2 * SERIES), (403, 2)],
)
def test_a_failing_gateway_is_retried_only_when_it_can_recover(
    backends, status, gateway_calls
):
    backends.answers["gateway"] = repeat(status)
    _edit("products")

    _run_task()

    assert backends.calls.count("gateway") == gateway_calls


@pytest.mark.parametrize("failing", ["pay_way", "shipping"])
def test_only_the_failed_one_of_a_surface_and_its_related_goes_again(
    backends, failing
):
    """``pay_way`` purges ``shipping`` with it, though ``shipping`` was never
    queued by name: either one failing is retried alone."""
    backends.answers[failing] = iter([503])
    _edit("pay_way")

    _run_task()

    assert backends.calls == ["pay_way", "shipping", failing]
    assert _waiting() == set()


def test_django_redis_being_away_is_retried(backends):
    stub = mock.Mock()
    stub.keys.side_effect = [RedisConnectionError("away"), [], [], []]
    _edit("tags")

    with mock.patch.object(cache_service, "cache_instance", stub):
        _run_task()

    # Two patterns a purge, the first of which failed once.
    assert stub.keys.call_count == 4
    assert _waiting() == set()


def test_a_retry_and_the_task_of_a_later_edit_share_the_work(backends, caplog):
    """The order of a failure, a commit while its retry waits, that commit's
    own task, and the retry."""
    backends.answers["loyalty"] = iter([503, 503])
    with mock.patch.object(
        core_tasks.invalidate_cache_surfaces_task, "apply_async"
    ) as queue:
        invalidation.mark_surface_stale("loyalty")
        assert queue.call_count == 1

        # The first task: it cleared the scheduled flag and asks to be
        # retried for what failed.
        with pytest.raises(CacheSurfacesPurgeFailed) as failure:
            invalidation.run_queued_purge()
        assert failure.value.surfaces == ["loyalty"]

        # A commit while that retry waits queues a task of its own.
        invalidation.mark_surface_stale("loyalty")
        invalidation.mark_surface_stale("redirects")
        assert queue.call_count == 2

        # That task purges each once. ``loyalty`` fails again and is not
        # new, so it starts no second series.
        backends.calls.clear()
        invalidation.run_queued_purge()
        assert backends.calls == ["loyalty", "redirects"]

        # The first series' retry finds it waiting and purges it.
        backends.calls.clear()
        invalidation.run_queued_purge(failure.value.surfaces)
        assert backends.calls == ["loyalty"]

    assert _waiting() == set()
    assert _errors(caplog) == []


def test_a_retry_whose_surface_another_task_purged_does_nothing(backends):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty")
    with pytest.raises(CacheSurfacesPurgeFailed) as failure:
        invalidation.run_queued_purge()
    _edit("loyalty")
    invalidation.run_queued_purge()

    backends.calls.clear()
    assert invalidation.run_queued_purge(failure.value.surfaces) == []
    assert backends.calls == []


def test_each_retry_waits_twice_as_long(backends):
    backends.answers["loyalty"] = repeat(503)
    task = core_tasks.invalidate_cache_surfaces_task
    _edit("loyalty")

    with mock.patch.object(task, "retry", wraps=task.retry) as retry:
        _run_task()

    assert [c.kwargs["countdown"] for c in retry.call_args_list] == [
        15,
        30,
        60,
        120,
        240,
    ]


def test_a_django_failure_that_is_no_outage_is_not_retried(backends):
    stub = mock.Mock()
    stub.keys.side_effect = [ValueError("a bug"), []]
    _edit("tags")

    with mock.patch.object(cache_service, "cache_instance", stub):
        _run_task()

    assert stub.keys.call_count == 2
    assert _waiting() == {"tags"}


@pytest.mark.parametrize(
    ("cause", "is_transient"),
    [(OperationalError("connection lost"), True), (None, False)],
    ids=["database-away", "no-primary-domain"],
)
def test_an_unresolved_store_host_is_transient_only_for_a_database_outage(
    backends, cause, is_transient
):
    error = nuxt_client.StoreHostUnresolvedError("acme")
    error.__cause__ = cause

    with mock.patch.object(
        nuxt_client, "_current_tenant_host", side_effect=error
    ):
        answer = nuxt_client.request_purge(["cache:nitro:handlers:x*"])

    assert answer.is_transient is is_transient
    assert backends.calls == []


def test_a_queued_page_the_storefront_refused_is_purged_again(backends):
    # The first request purges the surface's patterns, the second its pages.
    backends.answers["other"] = iter([200, 503])
    with mock.patch.object(
        core_tasks.invalidate_cache_surfaces_task, "apply_async"
    ):
        page_purge.QUEUE.add(["/blog/post/1/x"])

    _run_task()

    assert backends.calls == ["other"] * 4
    assert page_purge.QUEUE.claim() == []
    assert _waiting() == set()


def test_a_run_cut_short_before_it_kept_a_failure_leaves_the_claim(backends):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty")

    with (
        mock.patch.object(
            type(caches["default"]),
            "add_to_set",
            side_effect=RedisConnectionError("away"),
        ),
        pytest.raises(RedisConnectionError),
    ):
        invalidation.run_queued_purge()

    backends.calls.clear()
    assert invalidation.run_queued_purge() == ["loyalty"]
    assert backends.calls == ["loyalty"]


def test_a_failure_another_run_adds_during_a_purge_stays(backends):
    backends.answers["loyalty"] = iter([503])
    _edit("loyalty")
    with pytest.raises(CacheSurfacesPurgeFailed):
        invalidation.run_queued_purge()

    def post_while_another_run_fails(url, **kwargs):
        invalidation.cache.add_to_set(
            invalidation._FAILED_KEY, ["redirects"], timeout=60
        )
        return backends.post(url, **kwargs)

    with mock.patch("requests.post", post_while_another_run_fails):
        invalidation.run_queued_purge()

    assert _waiting() == {"redirects"}
