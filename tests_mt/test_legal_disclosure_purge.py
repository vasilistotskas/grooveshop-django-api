"""A seller detail a store's pages state purges that store's pages, through
the real chain: the receiver, the pending set, the store's own cache keys
and the purge the queued task runs in the store.

The main suite has no store schemas and patches the marker, so what it
cannot see is where each step writes: the commit may come after the block
that chose the store has ended, one transaction may write to two stores,
and a row in ``public`` is the platform's own.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.db import transaction
from django_tenants.utils import schema_context
from extra_settings.models import Setting

from core.cache.invalidation import run_queued_purge

pytestmark = pytest.mark.django_db

#: The surfaces a content page is cached in (``invalidated_by``), and the
#: products, whose pages name a store that is their manufacturer
#: (``product.signals.purge_products_on_seller_setting``), with what is
#: purged beside them (``related``).
PAGES = ["categories", "page_config", "products", "sitemap_seo", "tags"]


@pytest.fixture(autouse=True)
def _purging(settings):
    settings.DISABLE_CACHE = False
    with (
        mock.patch("core.tasks.invalidate_cache_surfaces_task.apply_async"),
        mock.patch("core.cache.service.CacheService.purge") as purge,
    ):
        purge.return_value = mock.Mock(
            failed_surfaces=[], django_headline=0, nuxt_headline=0
        )
        yield


def _seller(name: str) -> None:
    Setting.objects.update_or_create(
        name="INVOICE_SELLER_NAME",
        defaults={"value_type": Setting.TYPE_STRING, "value_string": name},
    )


def _purged(schema_name: str) -> list[str]:
    """What the task queued for *schema_name* purges there."""
    with schema_context(schema_name):
        return run_queued_purge()


def test_the_purge_reaches_the_store_after_its_block_ended(
    mt_tenant, django_capture_on_commit_callbacks
):
    """The callbacks run once the block that chose the store is over, on
    the public schema."""
    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic(), schema_context(mt_tenant.schema_name):
            _seller("Acme")

    assert (_purged(mt_tenant.schema_name), _purged("public")) == (PAGES, [])


def test_two_stores_in_one_transaction_each_get_their_purge(
    mt_tenant, mt_tenant_b, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        with schema_context(mt_tenant.schema_name):
            _seller("Acme")
        with schema_context(mt_tenant_b.schema_name):
            _seller("Beta")

    assert [
        _purged(schema)
        for schema in (mt_tenant.schema_name, mt_tenant_b.schema_name)
    ] == [PAGES, PAGES]


def test_the_platforms_own_row_purges_no_store(
    mt_tenant, django_capture_on_commit_callbacks
):
    """A public row (a ``migrate`` seeding a new setting's default writes
    one) changes no storefront; a purge from ``public`` would reach every
    store."""
    with django_capture_on_commit_callbacks(execute=True):
        with schema_context("public"):
            _seller("Platform")

    assert (_purged("public"), _purged(mt_tenant.schema_name)) == ([], [])
