"""A store's failed surfaces wait in its own keys and are retried in it."""

from __future__ import annotations

from unittest import mock

import pytest
import requests
from django_tenants.utils import schema_context

from core import tasks as core_tasks
from core.cache import invalidation

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _nothing_left_waiting(mt_tenant, mt_tenant_b):
    """This lane keeps the cache between tests."""
    yield
    for tenant in (mt_tenant, mt_tenant_b):
        with schema_context(tenant.schema_name):
            invalidation.cache.delete(invalidation._FAILED_KEY)


def test_one_stores_failed_surface_is_not_the_others(
    mt_tenant, mt_tenant_b, settings, django_capture_on_commit_callbacks
):
    settings.DISABLE_CACHE = False
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    settings.NUXT_CACHE_PURGE_TOKEN = "token"
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    hosts = {
        tenant.schema_name: tenant.domains.get(is_primary=True).domain
        for tenant in (mt_tenant, mt_tenant_b)
    }
    purged: list[str] = []

    def post(url, *, json, headers, timeout):
        purged.append(json["host"])
        response = requests.Response()
        down = json["host"] == hosts[mt_tenant.schema_name]
        response.status_code = 503 if down else 200
        response.url = url
        response._content = b"{}"
        return response

    def edit_and_run(schema_name: str, code: str) -> None:
        with (
            schema_context(schema_name),
            mock.patch.object(
                core_tasks.invalidate_cache_surfaces_task, "apply_async"
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            invalidation.mark_surface_stale(code)
        result = core_tasks.invalidate_cache_surfaces_task.apply(
            headers={"_schema_name": schema_name}
        )
        assert result.successful(), result.traceback

    def waiting(schema_name: str) -> set[str]:
        with schema_context(schema_name):
            return set(invalidation.cache.set_members(invalidation._FAILED_KEY))

    with mock.patch("requests.post", post):
        # Every retry runs in the store whose purge failed.
        edit_and_run(mt_tenant.schema_name, "loyalty")
        assert purged == [hosts[mt_tenant.schema_name]] * 6

        purged.clear()
        edit_and_run(mt_tenant_b.schema_name, "redirects")
        assert purged == [hosts[mt_tenant_b.schema_name]]

    assert waiting(mt_tenant.schema_name) == {"loyalty"}
    assert waiting(mt_tenant_b.schema_name) == set()
