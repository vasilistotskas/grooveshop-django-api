"""A store feature switch purges every page the storefront cached for it.

The storefront's navigation, footer and product cards show what a store
offers, and it serves cached renders of its pages (up to an hour for the
static ones). Nothing purged them on a switch, so a feature switched off
stayed on show until each copy expired.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from django.conf import settings
from extra_settings.models import Setting

from core.cache.nuxt import NuxtPurgeResult
from core.cache.service import PurgeReport, SurfaceResult
from core.cache.surfaces import STORE_PAGES_SURFACE
from core.exceptions import StorePagesPurgeFailed
from core.store_settings import declared_default, store_setting
from core.tasks import purge_store_pages_task
from tenant.features import (
    feature_plan_flags,
    feature_setting_gates,
    feature_setting_keys,
    preference_setting_keys,
)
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


def failed_purge() -> PurgeReport:
    return PurgeReport(
        surfaces=[SurfaceResult(code=STORE_PAGES_SURFACE, nuxt_error="503")]
    )


def test_a_failed_purge_is_retried():
    """One switch queues one purge: if the storefront fails it, nothing
    later makes up for it, and the feature stays on show."""
    with (
        patch(
            "core.cache.service.CacheService.purge",
            return_value=failed_purge(),
        ),
        patch("core.cache.nuxt.is_configured", return_value=True),
        pytest.raises(StorePagesPurgeFailed),
    ):
        purge_store_pages_task.run()


def test_an_unconfigured_purge_endpoint_is_not_retried():
    with (
        patch(
            "core.cache.service.CacheService.purge",
            return_value=failed_purge(),
        ),
        patch("core.cache.nuxt.is_configured", return_value=False),
    ):
        assert purge_store_pages_task.run()["status"] == "success"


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
