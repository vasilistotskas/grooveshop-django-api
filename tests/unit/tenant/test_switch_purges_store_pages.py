"""A store feature switch purges every page the storefront cached for it.

The storefront's navigation, footer and product cards show what a store
offers, and it serves cached renders of its pages (up to an hour for the
static ones). Nothing purged them on a switch, so a feature switched off
stayed on show until each copy expired.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
import requests
from django.conf import settings
from extra_settings.models import Setting

from core.cache.nuxt import NuxtPurgeResult
from core.cache.surfaces import STORE_PAGES_SURFACE
from core.exceptions import StorePagesPurgeFailed, StorePagesPurgeRefused
from core.store_settings import declared_default, store_setting
from core.tasks import purge_store_locales_task, purge_store_pages_task
from tenant.features import (
    feature_plan_flags,
    feature_setting_gates,
    feature_setting_keys,
    preference_setting_keys,
)
from tenant.models import TenantDomain
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

DISPATCH = "tenant.switches.dispatch_on_commit"


def purges(dispatch) -> list:
    return [
        c
        for c in dispatch.call_args_list
        if c.args[0] is purge_store_pages_task
    ]


@pytest.mark.parametrize(
    "key", sorted(feature_setting_keys() | preference_setting_keys())
)
def test_every_feature_or_preference_setting_purges_its_store_at_once(
    bind_tenant_and_schema, key
):
    """A preference is served in the tenant payload beside the features,
    so its switch purges the store's pages and the storefront's copy of
    the payload just the same."""
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))
    current = bool(store_setting(key))

    with patch(DISPATCH) as dispatch:
        switch_store_settings(**{key: not current})

    assert purges(dispatch) == [
        call(purge_store_pages_task, schema_name="shop_one")
    ]


def test_another_store_setting_purges_nothing(bind_tenant_and_schema):
    assert "PRODUCT_FEEDS_ENABLED" not in feature_setting_keys()
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))
    current = bool(Setting.get("PRODUCT_FEEDS_ENABLED", default=False))

    with patch(DISPATCH) as dispatch:
        switch_store_settings(PRODUCT_FEEDS_ENABLED=not current)

    assert purges(dispatch) == []


def test_saving_a_feature_setting_unchanged_purges_nothing(
    bind_tenant_and_schema,
):
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))

    # The first save is setup: its purge task would now run in
    # ``shop_one`` (an eager task binds its dispatching schema), which
    # has no store row to purge for.
    with patch(DISPATCH):
        switch_store_settings(PRODUCT_REVIEWS_ENABLED=False)

    with patch(DISPATCH) as dispatch:
        switch_store_settings(PRODUCT_REVIEWS_ENABLED=False)

    assert purges(dispatch) == []


def test_seeding_a_missing_feature_setting_purges_nothing(
    bind_tenant_and_schema,
):
    """extra-settings seeds a new schema's rows with ``get_or_create``,
    which inserts the blank value before it saves the default. A store
    that gains the row keeps the default it already had, so nothing
    switched; the blank insert used to read as one, and the migrate of a
    new schema queued (and, with no broker, crashed on) the purge."""
    gate = next(
        gate
        for gate in feature_setting_gates()
        if declared_default(gate.setting_key) is True
    )
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))
    Setting.objects.filter(name=gate.setting_key).delete()

    with patch(DISPATCH) as dispatch:
        Setting.set_defaults_from_settings()

    assert purges(dispatch) == []
    assert store_setting(gate.setting_key) is True


def test_a_switch_right_after_seeding_still_purges(bind_tenant_and_schema):
    gate = next(
        gate
        for gate in feature_setting_gates()
        if declared_default(gate.setting_key) is True
    )
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))
    Setting.objects.filter(name=gate.setting_key).delete()
    Setting.set_defaults_from_settings()

    with patch(DISPATCH) as dispatch:
        switch_store_settings(**{gate.setting_key: False})

    assert purges(dispatch) == [
        call(purge_store_pages_task, schema_name="shop_one")
    ]


def test_the_platforms_own_setting_purges_nothing():
    with patch(DISPATCH) as dispatch:
        switch_store_settings(PRODUCT_REVIEWS_ENABLED=False)
        switch_store_settings(PRODUCT_REVIEWS_ENABLED=True)

    assert purges(dispatch) == []


@pytest.mark.parametrize("flag", feature_plan_flags())
def test_every_plan_flag_purges_once_the_storefronts_copy_expired(flag):
    """The storefront reads plan flags from its copy of the resolve
    payload, so a purge before that copy expires could cache a page
    rendered from the old flag all over again."""
    tenant = store_tenant(f"shop_{flag}", **{flag: True})

    with patch(DISPATCH) as dispatch:
        setattr(tenant, flag, False)
        tenant.save()

    assert purges(dispatch) == [
        call(
            purge_store_pages_task,
            schema_name=f"shop_{flag}",
            countdown=settings.STOREFRONT_TENANT_CACHE_SECONDS,
        )
    ]


def test_a_tenant_save_that_leaves_the_flags_alone_purges_nothing():
    tenant = store_tenant("shop_rename")

    with patch(DISPATCH) as dispatch:
        tenant.store_name = "Renamed"
        tenant.save()

    assert purges(dispatch) == []


def test_a_partial_tenant_save_without_a_flag_purges_nothing():
    tenant = store_tenant("shop_partial", blog_enabled=True)

    with patch(DISPATCH) as dispatch:
        tenant.blog_enabled = False
        tenant.save(update_fields=["store_name"])

    assert purges(dispatch) == []


def test_the_task_purges_the_store_pages_surface_alone():
    with patch("core.cache.service.CacheService.purge") as purge:
        purge_store_pages_task.run()

    purge.assert_called_once_with([STORE_PAGES_SURFACE], include_related=False)


STORE_PURGES = [
    pytest.param(purge_store_pages_task, 1, id="pages"),
    # ``store_pages`` and ``sitemap_seo``.
    pytest.param(purge_store_locales_task, 2, id="locales"),
]


@pytest.fixture
def storefront(settings):
    """A configured purge endpoint; ``requests.post`` is what answers."""
    settings.NUXT_INTERNAL_BASE_URL = "http://storefront.test"
    settings.NUXT_CACHE_PURGE_TOKEN = "token"
    # An eager retry runs inside ``apply`` only when its ``Retry`` is not
    # raised out of it.
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    with patch("requests.post") as post:
        post.return_value = answer(200)
        yield post


def answer(status: int) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = b'{"matched": 1, "deleted": 1}'
    return response


def run_for_a_store(task, *, has_domain: bool = True):
    """The task and every retry it makes, in a store's schema."""
    tenant = store_tenant("shop_purge")
    if has_domain:
        TenantDomain.objects.create(
            domain="shop-purge.test", tenant=tenant, is_primary=True
        )
    return task.apply(headers={"_schema_name": tenant.schema_name})


@pytest.mark.parametrize(("task", "surfaces"), STORE_PURGES)
def test_a_failed_purge_is_retried(storefront, task, surfaces):
    """One change queues one purge: if the storefront fails it, nothing
    later makes up for it, and the old pages stay on show."""
    storefront.return_value = answer(503)

    result = run_for_a_store(task)

    assert isinstance(result.result, StorePagesPurgeFailed)
    assert storefront.call_count == surfaces * (task.max_retries + 1)


@pytest.mark.parametrize(("task", "surfaces"), STORE_PURGES)
@pytest.mark.parametrize("cause", ["wrong-token", "no-primary-domain"])
def test_what_no_retry_can_fix_fails_at_once_with_one_error(
    storefront, caplog, task, surfaces, cause
):
    storefront.return_value = answer(401)
    has_domain = cause == "wrong-token"

    result = run_for_a_store(task, has_domain=has_domain)

    assert result.state == "FAILURE"
    assert isinstance(result.result, StorePagesPurgeRefused)
    # One attempt at each surface, sent or refused for want of a host.
    assert storefront.call_count == (surfaces if has_domain else 0)
    attempts = [r for r in caplog.records if r.name == "core.cache.nuxt"]
    assert [r.levelname for r in attempts] == ["WARNING"] * surfaces
    assert [r.name for r in caplog.records if r.levelno >= logging.ERROR] == [
        "core.monitored_task"
    ]


def test_an_unconfigured_purge_endpoint_is_no_failure(storefront, settings):
    settings.NUXT_CACHE_PURGE_TOKEN = ""

    result = run_for_a_store(purge_store_pages_task)

    assert result.result["status"] == "success"
    storefront.assert_not_called()


def test_news_sitemap_switch_purges_robots_and_news(bind_tenant_and_schema):
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))
    switch_store_settings(NEWS_SITEMAP_ENABLED=False)
    with patch(DISPATCH) as dispatch:
        switch_store_settings(NEWS_SITEMAP_ENABLED=True)
    assert purges(dispatch) == [
        call(purge_store_pages_task, schema_name="shop_one")
    ]
    with (
        patch(
            "core.cache.nuxt.request_purge",
            return_value=NuxtPurgeResult(2, 2, 0),
        ) as purge,
        patch("core.cache.edge.schedule_purge") as edge,
    ):
        purge_store_pages_task.run()
    purge.assert_called_once_with(
        ["cache:nitro:handlers:settingsPublic*", "cache:nitro:routes:_:*"],
        dry_run=False,
        tenant_config=True,
    )
    edge.assert_called_once_with()
