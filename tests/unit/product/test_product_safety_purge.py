"""What a product page shows of its manufacturer never outlives a change.

The storefront caches the product's payload and its rendered pages
(the ``products`` surface), so a change to a manufacturer, to a brand's
manufacturer or to the legal identity of a store that is its products'
manufacturer has to purge them.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from extra_settings.models import Setting

from core.cache import invalidation
from core.cache.registry import get_surface
from product.factories.brand import BrandFactory
from product.factories.manufacturer import ManufacturerFactory
from tenant.legal_identity import SELLER_SETTING_KEYS

pytestmark = pytest.mark.django_db

STALE = "core.cache.invalidation.mark_surface_stale"


@pytest.fixture
def marked():
    """The surfaces marked stale by the receivers, which the suite leaves
    unconnected (``DISABLE_CACHE``)."""
    invalidation.connect_surface_invalidation(force=True)
    with patch.object(invalidation, "_mark_stale") as mark:
        yield mark
    invalidation.disconnect_surface_invalidation()


@pytest.fixture
def in_a_store(bind_tenant_and_schema):
    bind_tenant_and_schema(SimpleNamespace(schema_name="shop_one"))


def _write(name: str) -> Setting:
    setting, _created = Setting.objects.update_or_create(
        name=name,
        defaults={"value_type": Setting.TYPE_STRING, "value_string": "Acme"},
    )
    return setting


def test_a_manufacturers_change_purges_the_products():
    manufacturer = ManufacturerFactory()
    invalidation.connect_surface_invalidation(force=True)
    try:
        with patch.object(invalidation, "_mark_stale") as mark:
            manufacturer.save()
            manufacturer.delete()
    finally:
        invalidation.disconnect_surface_invalidation()

    assert mark.call_args_list == [call("products"), call("products")]


def test_a_brands_new_manufacturer_purges_the_products(marked):
    brand = BrandFactory()
    marked.reset_mock()

    brand.manufacturer = ManufacturerFactory()
    marked.reset_mock()
    brand.save()

    assert marked.call_args_list == [call("products")]


def test_the_surface_reaches_the_payload_and_the_rendered_page():
    patterns = get_surface("products").nuxt_patterns

    assert "cache:nitro:handlers:ProductDetailViewSet*" in patterns
    assert "cache:nitro:functions:builderDataProduct*" in patterns
    assert "cache:nitro:routes:_:*products*" in patterns


@pytest.mark.usefixtures("in_a_store")
@pytest.mark.parametrize("name", sorted(SELLER_SETTING_KEYS.values()))
def test_the_stores_legal_identity_purges_the_products(name):
    with patch(STALE) as stale:
        setting = _write(name)
        setting.delete()

    # The same settings purge the legal pages too (``page_config.signals``).
    products = [c for c in stale.call_args_list if c == call("products")]
    assert len(products) == 2, "the save and the deletion"


@pytest.mark.usefixtures("in_a_store")
def test_another_setting_purges_nothing():
    with patch(STALE) as stale:
        _write("RETURN_FEES")

    stale.assert_not_called()


def test_the_platforms_own_row_purges_nothing():
    with patch(STALE) as stale:
        _write("INVOICE_SELLER_NAME")

    stale.assert_not_called()
