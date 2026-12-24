"""``TenantConfig.preferences``: each store preference's state.

The switches the API does not refuse on (``STORE_PREFERENCES`` in
``src/tenant/features.py``) ride in the tenant payload beside ``features``, so a
client never reads them from a settings call that can fail, and never keeps
a default of its own for one.
"""

from __future__ import annotations

import pytest
from extra_settings.models import Setting

from core.store_settings import declared_default
from tenant.features import (
    CHECKOUT_REMINDERS,
    STORE_PREFERENCES,
    effective_preferences,
)
from tenant.models import Tenant
from tenant.serializers import (
    StorePreferencesSerializer,
    TenantConfigSerializer,
)
from tests.utils.checkout_reminders import set_reminder_hours
from tests.utils.staff import store_tenant
from tests.utils.store_settings import switch_store_settings

pytestmark = pytest.mark.django_db

EVERY = {*STORE_PREFERENCES, CHECKOUT_REMINDERS}


def _store() -> Tenant:
    return Tenant(schema_name="acme", name="Acme")


def test_the_api_names_every_preference_of_the_table():
    assert set(StorePreferencesSerializer().fields) == EVERY


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize(("name", "key"), list(STORE_PREFERENCES.items()))
def test_each_preference_reads_its_store_setting(name, key, on):
    switch_store_settings(**{key: on})

    assert effective_preferences(_store())[name] is on


@pytest.mark.parametrize(("name", "key"), list(STORE_PREFERENCES.items()))
def test_a_store_without_the_row_reads_the_declared_value(name, key):
    Setting.objects.filter(name=key).delete()

    assert effective_preferences(_store())[name] is bool(declared_default(key))


def test_the_platform_is_not_a_store():
    switch_store_settings(**dict.fromkeys(STORE_PREFERENCES.values(), True))
    set_reminder_hours(1)

    public = Tenant(schema_name="public", name="Platform")

    assert effective_preferences(public) == dict.fromkeys(EVERY, False)


def test_resolve_serves_them_under_preferences():
    switch_store_settings(
        STICKY_ADD_TO_CART_ENABLED=False, MOBILE_BOTTOM_NAV_ENABLED=True
    )

    data = TenantConfigSerializer(store_tenant("preference_store")).data

    assert data["preferences"]["sticky_add_to_cart"] is False
    assert data["preferences"]["mobile_bottom_nav"] is True
    assert set(data["preferences"]) == EVERY


@pytest.mark.parametrize("on", [True, False])
def test_resolve_serves_each_preference_as_the_store_set_it(on):
    switch_store_settings(**dict.fromkeys(STORE_PREFERENCES.values(), on))
    set_reminder_hours(*([1] if on else []))

    data = TenantConfigSerializer(store_tenant("preference_store")).data

    assert data["preferences"] == dict.fromkeys(EVERY, on)


def test_blog_faq_first_open_is_off_by_default():
    Setting.objects.filter(name="BLOG_FAQ_FIRST_OPEN_ENABLED").delete()

    data = TenantConfigSerializer(store_tenant("preference_store")).data

    assert data["preferences"]["blog_faq_first_open"] is False


@pytest.mark.parametrize(
    ("setting", "preference"),
    [
        ("BLOG_READING_AIDS_ENABLED", "blog_reading_aids"),
        ("BLOG_LISTEN_ENABLED", "blog_listen"),
    ],
)
def test_the_blog_reading_preferences_are_off_by_default(setting, preference):
    Setting.objects.filter(name=setting).delete()

    data = TenantConfigSerializer(store_tenant("preference_store")).data

    assert data["preferences"][preference] is False


def test_news_sitemap_is_off_by_default():
    Setting.objects.filter(name="NEWS_SITEMAP_ENABLED").delete()
    data = TenantConfigSerializer(store_tenant("news_store")).data
    assert data["preferences"]["news_sitemap"] is False


def test_news_sitemap_follows_the_blog_plan(bind_tenant_and_schema):
    tenant = store_tenant("news_store", blog_enabled=False)
    bind_tenant_and_schema(tenant)
    switch_store_settings(NEWS_SITEMAP_ENABLED=True)
    for enabled in (False, True):
        tenant.blog_enabled = enabled
        data = TenantConfigSerializer(tenant).data
        assert data["preferences"]["news_sitemap"] is enabled
