"""What a purge could not do waits in its own store and is retried there."""

from __future__ import annotations

from unittest import mock

import pytest
import requests
from django_tenants.utils import schema_context

from core import tasks as core_tasks
from core.cache import invalidation

pytestmark = pytest.mark.django_db

TASK = core_tasks.invalidate_cache_surfaces_task


@pytest.fixture(autouse=True)
def _nothing_left_waiting(mt_tenant, mt_tenant_b):
    """This lane keeps the cache between tests."""
    yield
    for tenant in (mt_tenant, mt_tenant_b):
        with schema_context(tenant.schema_name):
            for key in (
                invalidation._PENDING_KEY,
                invalidation._SCHEDULED_KEY,
                invalidation._FAILED_RUNS_KEY,
            ):
                invalidation.cache.delete(key)


def test_one_stores_outage_is_not_the_others(
    mt_tenant, mt_tenant_b, settings, django_capture_on_commit_callbacks
):
    settings.DISABLE_CACHE = False
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    settings.NUXT_CACHE_PURGE_TOKEN = "token"
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    down, up = mt_tenant.schema_name, mt_tenant_b.schema_name
    stores = {
        tenant.domains.get(is_primary=True).domain: tenant.schema_name
        for tenant in (mt_tenant, mt_tenant_b)
    }
    purged: list[str] = []
    messages: list[tuple[str, str, int]] = []

    def post(url, *, json, headers, timeout):
        store = stores[json["host"]]
        purged.append(store)
        response = requests.Response()
        response.status_code = 503 if store == down else 200
        response.url = url
        response._content = b"{}"
        return response

    def publish(*args, headers, task_id, countdown, **options) -> None:
        messages.append((headers["_schema_name"], task_id, countdown))

    def edit(schema_name: str, code: str) -> None:
        with (
            schema_context(schema_name),
            django_capture_on_commit_callbacks(execute=True),
        ):
            invalidation.mark_surface_stale(code)

    def run_next() -> None:
        schema_name, task_id, _ = messages.pop(0)
        with django_capture_on_commit_callbacks(execute=True):
            result = TASK.apply(
                task_id=task_id, headers={"_schema_name": schema_name}
            )
        assert result.successful(), result.traceback

    def waiting(schema_name: str) -> set[str]:
        with schema_context(schema_name):
            return set(
                invalidation.cache.set_members(invalidation._PENDING_KEY)
            )

    with (
        mock.patch("requests.post", post),
        mock.patch.object(TASK, "apply_async", publish),
    ):
        # Two failures: the retry runs in the store whose purge failed.
        edit(down, "loyalty")
        run_next()
        run_next()
        assert purged == [down, down]
        assert [(m[0], m[2]) for m in messages] == [(down, 20)]

        # The other store's edit has a task and a delay of its own.
        edit(up, "redirects")
        assert [(m[0], m[2]) for m in messages] == [(down, 20), (up, 10)]
        messages.reverse()
        run_next()
        assert purged == [down, down, up]
        assert [m[0] for m in messages] == [down]

    assert waiting(down) == {"loyalty:nuxt"}
    assert waiting(up) == set()
