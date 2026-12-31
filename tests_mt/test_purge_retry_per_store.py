"""What a purge could not do waits in its own store, and the sweep of every
store repeats it there."""

from __future__ import annotations

from unittest import mock

import pytest
import requests
from django.utils import timezone
from django_tenants.utils import schema_context
from redis.exceptions import ConnectionError as RedisConnectionError

from core import tasks as core_tasks
from core.cache import invalidation
from core.cache.backends import Backend

pytestmark = pytest.mark.django_db

TASK = core_tasks.invalidate_cache_surfaces_task


@pytest.fixture(autouse=True)
def _nothing_left_waiting(mt_tenant, mt_tenant_b):
    """This lane keeps the cache between tests."""
    yield
    for schema_name in (
        "public",
        mt_tenant.schema_name,
        mt_tenant_b.schema_name,
    ):
        with schema_context(schema_name):
            for key in (
                invalidation._PENDING_KEY,
                invalidation._SCHEDULED_KEY,
                *(f"{invalidation._WAITING_KEY}:{b}" for b in Backend),
            ):
                invalidation.cache.delete(key)


def test_the_sweep_repeats_each_stores_own_failure(
    mt_tenant, mt_tenant_b, settings, django_capture_on_commit_callbacks
):
    settings.DISABLE_CACHE = False
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    settings.NUXT_CACHE_PURGE_TOKEN = "token"
    down, up = mt_tenant.schema_name, mt_tenant_b.schema_name
    stores = {
        tenant.domains.get(is_primary=True).domain: tenant.schema_name
        for tenant in (mt_tenant, mt_tenant_b)
    }
    # The sweep reaches suspended stores: their purges run like any other's.
    type(mt_tenant).objects.filter(pk=mt_tenant.pk).update(
        suspended_at=timezone.now()
    )
    purged: list[str] = []
    waiting: list[str] = []

    def post(url, *, json, headers, timeout):
        store = stores[json["host"]]
        purged.append(store)
        response = requests.Response()
        response.status_code = 503 if store == down else 200
        response.url = url
        response._content = b"{}"
        return response

    def publish(*args, headers, **options) -> None:
        waiting.append(headers["_schema_name"])

    def edit(schema_name: str, code: str) -> None:
        with (
            schema_context(schema_name),
            django_capture_on_commit_callbacks(execute=True),
        ):
            invalidation.mark_surface_stale(code)

    def run_all() -> None:
        while waiting:
            result = TASK.apply(headers={"_schema_name": waiting.pop(0)})
            assert result.successful(), result.traceback

    def sweep() -> int:
        with django_capture_on_commit_callbacks(execute=True):
            return invalidation.queue_owed_purges()

    def pending(schema_name: str) -> set[str]:
        with schema_context(schema_name):
            return set(
                invalidation.cache.set_members(invalidation._PENDING_KEY)
            )

    with (
        mock.patch("requests.post", post),
        mock.patch.object(TASK, "apply_async", publish),
    ):
        assert sweep() == 0
        edit(down, "loyalty")
        edit(up, "redirects")
        run_all()
        assert purged == [down, up]
        assert (pending(down), pending(up)) == ({"loyalty:nuxt"}, set())

        # Only the store with something left, in that store.
        assert sweep() == 1
        assert waiting == [down]
        run_all()
        assert purged == [down, up, down]
        assert pending(down) == {"loyalty:nuxt"}

        # A write in the public schema waits in that schema's own set.
        with schema_context("public"):
            invalidation.cache.add_to_set(
                invalidation._PENDING_KEY, ["redirects"], timeout=60
            )
        assert sweep() == 2
        assert waiting == ["public", down]


def test_edits_made_while_redis_is_away_come_back_to_their_own_store(
    mt_tenant, mt_tenant_b, settings, django_capture_on_commit_callbacks
):
    settings.DISABLE_CACHE = False
    edits = {
        mt_tenant.schema_name: "loyalty",
        mt_tenant_b.schema_name: "redirects",
    }
    carry = core_tasks.add_purge_names_task

    with (
        mock.patch.object(
            invalidation.cache,
            "add_to_set",
            side_effect=RedisConnectionError("away"),
        ),
        mock.patch.object(carry, "apply_async") as publish,
    ):
        for schema_name, code in edits.items():
            with (
                schema_context(schema_name),
                django_capture_on_commit_callbacks(execute=True),
            ):
                invalidation.mark_surface_stale(code)
    assert publish.call_count == 2

    with mock.patch.object(TASK, "apply_async") as purge:
        for message in publish.call_args_list:
            with django_capture_on_commit_callbacks(execute=True):
                result = carry.apply(
                    message.kwargs["args"], headers=message.kwargs["headers"]
                )
            assert result.successful(), result.traceback

    for schema_name, code in edits.items():
        with schema_context(schema_name):
            assert invalidation.cache.set_members(
                invalidation._PENDING_KEY
            ) == {code}
    assert [c.kwargs["headers"]["_schema_name"] for c in purge.mock_calls] == [
        *edits
    ]
